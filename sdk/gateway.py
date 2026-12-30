"""Unified LLM, Rerank, Embedding, Token Usage Tracking, and bounded background queue gateway."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from contextvars import Context, ContextVar
from typing import Any

from . import embedding
from .embed_cache import EmbedCache
from .gateway_capacity import GatewayCapacity
from .gateway_errors import _format_exc, sanitize_error_text
from .gateway_scope import _CALLER, _BgJob
from .gateway_scope import _ScopedLLMGateway as _ScopedLLMGateway
from .usage import TokenUsageRecord, _as_nonneg_int, parse_usage, token_total
from .usage import estimate_tokens as estimate_tokens
from .usage import extract_or_estimate_usage as extract_or_estimate_usage

logger = logging.getLogger("chat_dynamics.sdk.gateway")

# wait_for runs the backend in a child task. Share one capture per call.
_CAPTURE: ContextVar[dict[str, Any] | None] = ContextVar("_dynamics_capture", default=None)
_IN_BG_JOB: ContextVar[str | None] = ContextVar("_dynamics_sdk_in_bg", default=None)
_PUBLIC_JOB = ContextVar("_dynamics_public_job", default=False)
_BG_MAX_DEFER_SECONDS = 45.0
_BG_MIN_ACQUIRE_SECONDS = 60.0


class LLMGateway:
    """Resource-bounded gateway keeping concurrency, queues, and token telemetry safe on 2G RAM hosts."""

    def __init__(
        self,
        *,
        concurrency_limit: int = 2,
        bg_queue_maxsize: int = 32,
        bg_workers: int = 1,
        bg_per_plugin_limit: int = 8,
        default_timeout: float = 30.0,
    ) -> None:
        self._limit = max(1, concurrency_limit)
        self._bg_max = max(1, bg_queue_maxsize)
        self._bg_workers = max(1, bg_workers)
        self._bg_per_plugin_limit = max(1, bg_per_plugin_limit)
        self._timeout = default_timeout
        self._sem: GatewayCapacity | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._bg_q: asyncio.Queue[_BgJob] | None = None
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_owner_counts: dict[str, int] = {}
        self._bg_inflight: dict[asyncio.Task[Any], _BgJob] = {}
        self._backends: dict[str, Callable[..., Awaitable[Any]] | None] = {"chat": None, "rerank": None, "embed": None}
        self._binding = {kind: 0 for kind in self._backends}
        self._usage_policy: Any = None
        self._budget: Any = None
        self._usage_listener: Callable[[TokenUsageRecord], Any] | None = None
        self._embed_cache = EmbedCache()
        self._embedding_route = None
        self.chat_generation = 0
        self._chat_service = None
        self._stats = {
            "inflight": 0, "completed": 0, "errors": 0, "bg_queued": 0, "bg_dropped": 0, "tokens_total": 0,
            "bg_deferred": 0, "bg_requeued": 0, "bg_expired": 0, "bg_max_wait_ms": 0,
        }

    def bind_chat(self, fn: Callable[..., Awaitable[str]] | None, *, resolve_service=None) -> None:
        self.chat_generation += 1
        self._binding["chat"] += 1
        self._chat_service = resolve_service
        self._backends["chat"] = fn

    def resolve_chat_service(self, provider_id: str):
        if self._chat_service:
            return self._chat_service(provider_id)
        return frozenset({"id:" + provider_id}) if provider_id and self._backends["chat"] else frozenset()

    def chat_retry_after(self, provider_id: str = "") -> float:
        """Read the live circuit without reserving a foreground recovery probe."""
        retry = getattr(self._budget, "circuit_retry_after", None)
        if not callable(retry):
            return 0.0
        if provider_id:
            return retry(provider_id)
        return max((retry(k[3:]) for k in self.resolve_chat_service("") if k.startswith("id:")), default=0.0)

    def bind_rerank(self, fn: Callable[..., Awaitable[list[dict[str, Any]]]] | None) -> None:
        self._binding["rerank"] += 1
        self._backends["rerank"] = fn

    def bind_embed(self, fn: Callable[..., Awaitable[list[list[float]]]] | None, *, resolve_route=None) -> None:
        self._binding["embed"] += 1
        if self._backends["embed"] is not fn or self._embedding_route is not resolve_route:
            self.clear_embed_cache()
        self._embedding_route = resolve_route
        self._backends["embed"] = fn

    def embedding_signature(self, provider_id: str = "") -> tuple[str, str, str, int]:
        """Identify a persistent index without sending a probe. Zero means the dimension is not advertised."""
        if self._embedding_route is None:
            return provider_id, "", "sdk", 0
        return self._embedding_route(provider_id).signature

    def bind_budget(self, budget: Any) -> None:
        """Attach an optional priority budget scheduler so background jobs yield to interactive replies."""
        self._budget = budget

    def unbind_all(self) -> None:
        """Clear bound host backends, budget scheduler, and embed cache (safe on Core unload/hot-reload)."""
        self.bind_chat(None)
        self.bind_rerank(None)
        self.bind_embed(None)
        self._budget = None

    def clear_embed_cache(self) -> None:
        """Clear the short-TTL embedding cache and any tracked in-flight keys."""
        self._embed_cache.clear()

    def configure(self, *, concurrency_limit: int | None = None, default_timeout: float | None = None) -> None:
        """Dynamically adjust gateway concurrency semaphore and default timeout."""
        if concurrency_limit is not None:
            new_limit = max(1, min(32, int(concurrency_limit)))
            if new_limit != self._limit:
                self._limit = new_limit
                if self._sem is not None:
                    self._sem.resize(new_limit)
        if default_timeout is not None:
            self._timeout = max(1.0, float(default_timeout))

    def bind_usage_policy(self, policy: Any, *, expected: Any = None) -> None:
        if expected is None or self._usage_policy is expected:
            self._usage_policy = policy

    def set_usage_listener(self, listener: Callable[[TokenUsageRecord], Any] | None) -> None:
        """Register a fail-open usage telemetry listener (zero overhead when ``None``)."""
        self._usage_listener = listener

    @staticmethod
    def capture_raw_response(raw_resp: Any) -> None:
        """Attach a provider's raw response inside a bound backend so real usage is extracted."""
        if (capture := _CAPTURE.get()) is not None:
            capture["raw"] = raw_resp

    @staticmethod
    def capture_provider_id(provider_id: str) -> None:
        """Attach the resolved host provider ID inside a bound backend for telemetry attribution."""
        if provider_id and str(provider_id).strip():
            if (capture := _CAPTURE.get()) is not None:
                capture["provider"] = str(provider_id).strip()

    @staticmethod
    def topic_query() -> str:
        """Return the current turn only for an explicitly scoped Core topic ranking."""
        return str((_CAPTURE.get() or {}).get("topic") or "")

    @staticmethod
    def confirm_rerank_sidecar(documents: list[str]) -> None:
        """The bound backend verified the actual endpoint for this call only."""
        if (capture := _CAPTURE.get()) is not None:
            capture["sidecar"] = True
            capture["documents"] = documents

    def record_usage(
        self, *, plugin_id: str = "chat_dynamics", call_type: str = "chat", provider_id: str = "", model: str = "",
        umo: str = "", raw_resp: Any = None, prompt_text: str = "", output_text: str = "",
        prompt_tokens: int | None = None, completion_tokens: int | None = None, total_tokens: int | None = None,
        cached_tokens: int | None = None, background: bool | None = None,
        latency_ms: float = 0.0, estimated: bool | None = None, ok: bool = True, error: str = "",
    ) -> TokenUsageRecord:
        """Normalize and emit a ``TokenUsageRecord`` to the registered listener (fail-open)."""
        if prompt_tokens is None and completion_tokens is None and total_tokens is None:
            p, c, t, est, detected_model, cache, reported, source = parse_usage(raw_resp, prompt_text, output_text)
            if cached_tokens is None:
                cached_tokens = cache
        else:
            p = _as_nonneg_int(prompt_tokens)
            c = _as_nonneg_int(completion_tokens)
            t, reported, source = token_total(p, c, total_tokens, bool(estimated))
            est = False if estimated is None else bool(estimated)
            detected_model = ""
        scope = _IN_BG_JOB.get()
        if background is None:
            background = scope is not None or (call_type == "autonomy" and plugin_id == "chat_dynamics")
        if call_type in {"decision", "recipient"}:
            background = False
        estimated_flag = est if estimated is None else bool(estimated)
        session = str(umo or "").strip() or scope or ""
        rec = TokenUsageRecord(
            plugin_id=plugin_id or "chat_dynamics",
            call_type=call_type or "chat",
            provider_id=str(provider_id or ""),
            model=str(detected_model or model or ""),
            umo=session,
            usage_scope="session" if session else ("public" if _PUBLIC_JOB.get() else "unknown"),
            prompt_tokens=p,
            completion_tokens=c,
            total_tokens=t,
            reported_total_tokens=reported,
            total_source=source,
            cached_tokens=cached_tokens if type(cached_tokens) is int and 0 <= cached_tokens <= p else None,
            background=background,
            usage_source=("estimated" if estimated_flag else "reported") if t or p or c else "unknown",
            latency_ms=round(max(0.0, float(latency_ms)), 2),
            estimated=estimated_flag,
            ok=bool(ok),
            error=sanitize_error_text(error),
        )
        self._stats["tokens_total"] += rec.total_tokens
        listener = self._usage_listener
        if self._usage_policy is not None:
            try:
                self._usage_policy.record(rec, listener)
            except Exception as exc:
                logger.warning("Usage policy failed: %s", type(exc).__name__)
        if listener is not None:
            try:
                res = listener(rec)
                if inspect.isawaitable(res):
                    try:
                        asyncio.get_running_loop().create_task(res)
                    except RuntimeError:
                        pass
            except Exception as exc:
                logger.warning("LLMGateway usage listener failed: %s", exc)
        return rec

    async def _run(self, kind: str, timeout: float | None, *args: Any, _autonomy_bg: bool = False, **kwargs: Any) -> Any:
        fn = self._backends.get(kind)
        if fn is None:
            raise RuntimeError(f"LLMGateway '{kind}' backend is not bound.")
        binding = self._binding[kind]
        eff_timeout = self._timeout if timeout is None else timeout
        pid = str(kwargs.get("provider_id") or "").strip()
        circuit = getattr(self._budget, "provider_circuit", None)

        async def dispatch() -> Any:
            # wait_for can schedule a child task after the old registration was removed.
            caller = _CALLER.get()
            if caller is not None and caller._gw is self:
                caller.require_active()
            if binding != self._binding[kind]:
                raise RuntimeError(f"LLMGateway '{kind}' backend changed while waiting.")
            return await fn(*args, **kwargs)

        async def _exec_sem() -> Any:
            loop = asyncio.get_running_loop()
            if self._sem is None or self._sem_loop is not loop:
                self._sem, self._sem_loop = GatewayCapacity(self._limit), loop
            async with self._sem:
                # SDK jobs and nested replies already hold admission. All paths
                # must still check the model after waiting for this semaphore.
                with circuit(pid, nested=True) if callable(circuit) else nullcontext():
                    self._stats["inflight"] += 1
                    try:
                        res = await asyncio.wait_for(dispatch(), timeout=eff_timeout)
                        self._stats["completed"] += 1
                        return res
                    except Exception:
                        self._stats["errors"] += 1
                        raise
                    finally:
                        self._stats["inflight"] -= 1

        background = _IN_BG_JOB.get() is not None
        in_fg = bool(getattr(self._budget, "is_in_foreground", lambda: False)())
        holds = getattr(self._budget, "holds_admission", None)
        admitted = holds() if callable(holds) else background or in_fg
        if admitted and not in_fg and callable(reg_bg := getattr(self._budget, "register_bg_provider", None)):
            reg_bg(pid)
        if not admitted and callable(getattr(self._budget, "run", None)):
            purpose = "background" if background or _autonomy_bg else "routing"
            wait = 110.0 if purpose == "background" else max(float(eff_timeout), 15.0)
            capture = _CAPTURE.get()
            topic_rank = getattr(self._budget, "run_topic_rerank", None)
            if purpose == "routing" and kind == "rerank" and capture and capture.get("topic") and callable(topic_rank):
                return await topic_rank(_exec_sem, provider_id=pid, acquire_timeout=wait,
                                        confirmed=lambda: capture.get("sidecar") is True)
            return await self._budget.run(purpose, _exec_sem, provider_id=pid, acquire_timeout=wait)
        return await _exec_sem()

    async def _call_tracked(
        self, call_type: str, *, prompt_text: str, provider_id: str, timeout: float | None,
        plugin_id: str, umo: str, model: str, args: tuple[Any, ...], kwargs: dict[str, Any],
        output_from_res: bool = False, usage_type: str = "", topic_text: str = "",
    ) -> Any:
        t0 = time.perf_counter()
        capture = {"owner": plugin_id or "chat_dynamics", "chat_generation": self.chat_generation,
                   "core_text": plugin_id in ("chat_dynamics", "") and call_type == "chat" and usage_type != "autonomy"}
        if call_type == "chat" and (trace := kwargs.pop("_service_trace", None)) is not None:
            capture["service_trace"] = trace
        if call_type == "rerank" and umo and plugin_id == "chat_dynamics" and provider_id and topic_text.strip():
            capture["topic"] = topic_text
        tok = _CAPTURE.set(capture)
        try:
            res = await self._run(call_type, timeout, *args, _autonomy_bg=usage_type == "autonomy", **kwargs)
            if (trace := capture.get("service_trace")) is not None and "actual" not in trace:
                trace["actual"] = self.resolve_chat_service(capture.get("provider") or provider_id)
            if capture.get("sidecar") and topic_text:
                prompt_text = topic_text + "\n" + "\n".join(capture["documents"])
            raw_resp = capture.get("raw")
            if self._usage_policy is not None or self._usage_listener is not None or (output_from_res and raw_resp is not None):
                self.record_usage(
                    plugin_id=plugin_id or "chat_dynamics", call_type=usage_type or call_type,
                    provider_id=capture.get("provider") or provider_id, model=model, umo=umo,
                    raw_resp=raw_resp, prompt_text=prompt_text,
                    output_text=str(res or "") if output_from_res else "",
                    latency_ms=(time.perf_counter() - t0) * 1000.0, ok=True,
                )
            return res
        except Exception as exc:
            if self._usage_policy is not None or self._usage_listener is not None:
                self.record_usage(
                    plugin_id=plugin_id or "chat_dynamics", call_type=usage_type or call_type,
                    provider_id=capture.get("provider") or provider_id, model=model, umo=umo,
                    raw_resp=capture.get("raw", exc), estimated=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0, ok=False,
                    error=_format_exc(exc, timeout=self._timeout if timeout is None else timeout),
                )
            raise
        finally:
            _CAPTURE.reset(tok)

    async def chat(
        self, prompt: str, *, system: str = "", provider_id: str = "", timeout: float | None = None,
        plugin_id: str = "", umo: str = "", model: str = "", call_type: str = "chat", **kwargs: Any,
    ) -> str:
        call_kwargs = dict(kwargs)
        chat_fn = self._backends.get("chat")
        if umo and chat_fn is not None:
            try:
                sig = inspect.signature(chat_fn)
                if "umo" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                    call_kwargs["umo"] = umo
            except (TypeError, ValueError):
                pass
        return await self._call_tracked(
            "chat", prompt_text=f"{system}\n{prompt}" if system else prompt, provider_id=provider_id,
            timeout=timeout, plugin_id=plugin_id, umo=umo, model=model, args=(prompt,),
            kwargs={"system": system, "provider_id": provider_id, **call_kwargs}, output_from_res=True, usage_type=call_type,
        )

    async def rerank_topic(
        self, query: str, documents: list[str], *, topic_text: str, top_n: int, provider_id: str, timeout: float, umo: str,
    ) -> list[dict[str, Any]]:
        """An explicit Core route, separate from memory retrieval and plugin reranks."""
        return await self._call_tracked(
            "rerank", prompt_text=query + "\n" + "\n".join(documents), provider_id=provider_id,
            timeout=timeout, plugin_id="chat_dynamics", umo=umo, model="", args=(query, documents),
            kwargs={"top_n": top_n, "provider_id": provider_id}, topic_text=topic_text,
        )

    async def rerank(
        self, query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "",
        timeout: float | None = None, plugin_id: str = "", umo: str = "", model: str = "",
    ) -> list[dict[str, Any]]:
        return await self._call_tracked(
            "rerank", prompt_text=query + "\n" + "\n".join(documents), provider_id=provider_id,
            timeout=timeout, plugin_id=plugin_id, umo=umo, model=model, args=(query, documents),
            kwargs={"top_n": top_n, "provider_id": provider_id},
        )

    async def embed(
        self, texts: list[str], *, provider_id: str = "", timeout: float | None = None,
        plugin_id: str = "", umo: str = "", model: str = "",
    ) -> list[list[float]]:
        return await embedding.embed(self, texts, provider_id=provider_id, timeout=timeout,
                                     plugin_id=plugin_id, umo=umo, model=model)

    def _release_owner(self, job: _BgJob) -> None:
        owner = job.owner
        if not owner or job.released:
            return
        job.released = True
        remaining = self._bg_owner_counts.get(owner, 0) - 1
        if remaining <= 0:
            self._bg_owner_counts.pop(owner, None)
        else:
            self._bg_owner_counts[owner] = remaining

    def submit_background(
        self, coro_factory: Callable[[], Awaitable[Any]], *, name: str = "bg",
        timeout: float | None = None, plugin_id: str = "", on_drop: Callable[[], None] | None = None,
        deferrable_umo: str | None = None,
    ) -> bool:
        scope = _CALLER.get()
        if scope is not None and scope._gw is not self:
            scope = None
        if scope is not None and not scope.active():
            return False
        loop = asyncio.get_running_loop()
        if self._bg_q is None or self._bg_loop is not loop or not any(not t.done() for t in self._bg_tasks):
            self._bg_q = asyncio.Queue(maxsize=self._bg_max)
            self._bg_owner_counts.clear()
            self._bg_inflight.clear()
            self._bg_tasks = [
                Context().run(loop.create_task, self._drain(), name=f"dynamics-sdk-bg-{i}")
                for i in range(self._bg_workers)
            ]
            self._bg_loop = loop
        owner = scope._plugin_id if scope is not None else plugin_id or (name.split(":", 1)[0] if ":" in name else "")
        job = _BgJob(owner=owner, name=name, factory=coro_factory, timeout=timeout, on_drop=on_drop,
                     deferrable_umo=deferrable_umo, scope=scope, submitted_at=time.monotonic())
        if owner and self._bg_owner_counts.get(owner, 0) >= self._bg_per_plugin_limit:
            self._stats["bg_dropped"] += 1
            logger.warning("LLMGateway per-plugin limit reached for '%s'; dropped '%s'.", owner, name)
            job.fire_drop()
            return False
        try:
            self._bg_q.put_nowait(job)
            if owner:
                self._bg_owner_counts[owner] = self._bg_owner_counts.get(owner, 0) + 1
            self._stats["bg_queued"] += 1
            return True
        except asyncio.QueueFull:
            self._stats["bg_dropped"] += 1
            logger.warning("LLMGateway background queue full; dropped '%s'.", name)
            job.fire_drop()
            return False

    async def _run_bg_job(self, job: _BgJob, limit: float) -> Any:
        policy = self._usage_policy
        scope = policy.job_scope(job.owner, job.name, job.deferrable_umo) if policy is not None else None
        bg_tok = _IN_BG_JOB.set(scope or "")
        public_token = _PUBLIC_JOB.set(scope == "")
        try:
            budget = self._budget
            aged_at = job.submitted_at + _BG_MAX_DEFER_SECONDS
            acquire_timeout = max(float(limit), _BG_MIN_ACQUIRE_SECONDS)
            # Preserve the execution timeout. A preemption must not restart either
            # the grace allowance or the subsequent admission window.
            deadline = aged_at + acquire_timeout
            wait_turn = getattr(budget, "wait_for_background_turn", None)
            if callable(wait_turn):
                admitted = await wait_turn(aged_at=aged_at, deadline=deadline)
            else:
                # A legacy idle estimate cannot distinguish active work from grace.
                # Never infer that the foreground has finished from elapsed time alone.
                idle = getattr(budget, "foreground_idle_remaining", None)
                while callable(idle) and (remaining := deadline - time.monotonic()) > 0:
                    if (delay := min(float(idle()), remaining, 1.0)) <= 0:
                        break
                    await asyncio.sleep(delay)
                admitted = budget is None or time.monotonic() < deadline
            if not job.active():
                job.fire_drop()
                return None
            age_ms = int((time.monotonic() - job.submitted_at) * 1000)
            self._stats["bg_max_wait_ms"] = max(self._stats["bg_max_wait_ms"], age_ms)
            if not admitted:
                self._stats["bg_expired"] += 1
                self._stats["bg_dropped"] += 1
                job.fire_drop()
                return None

            async def execute() -> Any:
                current = self._usage_policy
                if current is not None and scope is not None:
                    try:
                        if not current.admit(scope):
                            self._stats["bg_deferred"] += 1
                            job.fire_drop()
                            return None
                    except Exception as exc:
                        logger.warning("Usage admission unavailable: %s", type(exc).__name__)
                return await asyncio.wait_for(job.invoke(), timeout=limit)

            if callable(getattr(budget, "run", None)):
                return await budget.run(
                    "background", execute,
                    provider_id="", acquire_timeout=acquire_timeout,
                )
            return await execute()
        finally:
            _IN_BG_JOB.reset(bg_tok)
            _PUBLIC_JOB.reset(public_token)

    def _drop_queued(self, owner_filter: str | None = None) -> int:
        if self._bg_q is None:
            return 0
        kept: list[_BgJob] = []
        dropped: list[_BgJob] = []
        while not self._bg_q.empty():
            job = self._bg_q.get_nowait()
            if owner_filter is None or job.owner == owner_filter:
                dropped.append(job)
                self._release_owner(job)
                self._bg_q.task_done()
            else:
                kept.append(job)
        for job in kept:
            self._bg_q.put_nowait(job)
            self._bg_q.task_done()  # Balance the original get for the retained job.
        for job in dropped:
            job.fire_drop()
        return len(dropped)

    def cancel_plugin(self, plugin_id: str) -> int:
        """Cancel queued and in-flight background jobs owned by ``plugin_id`` and invoke ``on_drop``."""
        if not (pid := str(plugin_id or "").strip()):
            return 0
        cancelled = self._drop_queued(pid)
        for task, job in list(self._bg_inflight.items()):
            if job.owner != pid or job.dropped:
                continue
            self._release_owner(job)
            # A preemption may already be complete but not yet handled by _drain.
            if task.done() and not task.cancelled() and task.exception() is None:
                continue
            job.fire_drop()
            task.cancel()
            cancelled += 1
        return cancelled

    async def _drain(self) -> None:
        assert self._bg_q is not None
        while True:
            job = await self._bg_q.get()
            requeued, limit = False, (self._timeout if job.timeout is None else job.timeout)
            run_task: asyncio.Task[Any] | None = None
            try:
                if not job.active():
                    job.fire_drop()
                    continue
                run_task = job.context.run(
                    asyncio.create_task, self._run_bg_job(job, limit), name=f"dynamics-bg-run:{job.name}",
                )
                self._bg_inflight[run_task] = job
                await run_task
            except asyncio.CancelledError:
                if run_task is not None and not run_task.done():
                    run_task.cancel()
                    try:
                        await run_task
                    except (asyncio.CancelledError, Exception):
                        pass
                job.fire_drop()
                if (cur := asyncio.current_task()) is not None and cur.cancelling() > 0:
                    raise
            except Exception as exc:
                if not job.active():
                    job.fire_drop()
                    continue
                if type(exc).__name__ == "BackgroundPreemptedError":
                    try:
                        self._bg_q.put_nowait(job)
                        self._stats["bg_requeued"] += 1
                        requeued = True
                        logger.info("Background task '%s' preempted by foreground; re-queued.", job.name)
                    except asyncio.QueueFull:
                        self._stats["bg_dropped"] += 1
                        logger.warning("Background task '%s' preempted and queue full; dropped.", job.name)
                        job.fire_drop()
                else:
                    # Acquisition errors can occur before the job factory starts.
                    job.fire_drop()
                    self._stats["errors"] += 1
                    logger.warning("Background task '%s' failed: %s", job.name, _format_exc(exc, timeout=limit))
            finally:
                if run_task is not None:
                    self._bg_inflight.pop(run_task, None)
                if not requeued:
                    self._release_owner(job)
                self._bg_q.task_done()

    def stats(self) -> dict[str, int]:
        return {
            **self._stats, **self._embed_cache.stats(),
            "bg_pending": self._bg_q.qsize() if self._bg_q else 0,
            "bg_workers": self._bg_workers, "concurrency_limit": self._limit,
        }

    async def shutdown(self) -> None:
        self._drop_queued(None)
        for task in self._bg_tasks:
            if not task.done():
                task.cancel()
        for task in self._bg_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._bg_tasks, self._bg_q, self._bg_loop = [], None, None
        self._bg_owner_counts.clear()
        self._bg_inflight.clear()
