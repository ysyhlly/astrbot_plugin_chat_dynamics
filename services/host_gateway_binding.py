"""AstrBot host LLM gateway binding and reply-response helpers."""

from __future__ import annotations

import contextlib
import inspect
import logging
from typing import Any

from ..sdk import model_profiles as profiles
from . import astra_vision, embedding_route, group_video, reply_route, service_identity, vision_route
from . import group_interaction as gi
from . import host_providers as hp
from .budget import BudgetBusyError
from .graph_support import compress_topic_documents, distinct_topic_match, topic_count
from .image_intent import history_image_limit, images_disabled
from .local_tasks import JSON_TASKS, local_endpoint, status_note, structured
from .provider_failure import auth_failure
from .vision_route import image_support, native_call

logger = logging.getLogger("chat_dynamics.host")

def _extract_reply_text(resp: Any) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    structured = False
    for attr in ("completion_text", "text", "content"):
        if hasattr(resp, attr):
            structured = True
            val = getattr(resp, attr, None)
            if isinstance(val, str) and val.strip():
                return val
    llm_resp = getattr(resp, "llm_response", None)
    if llm_resp is not None:
        structured = True
        val = getattr(llm_resp, "completion_text", None)
        if isinstance(val, str) and val.strip():
            return val
    return "" if structured else str(resp or "")


def _is_image_bad_request(exc: BaseException) -> bool:
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(k in low for k in ("badrequest", "400", "invalid_request")) and any(
        k in low for k in ("image", "png", "jpeg", "webp", "gif", "multimodal", "vision", "base64", "content[")
    )


def _check_err_response(resp: Any) -> None:
    if getattr(resp, "role", None) == "err":
        detail = str(getattr(resp, "completion_text", "") or "LLM returned error response").strip()
        raise RuntimeError(detail[:300])


def bind_host_budget_locality(context: Any, budget: Any) -> bool:
    """Bind `host_providers.resolve_provider_locality` onto `budget` when both sides support it."""
    resolver = getattr(hp, "resolve_provider_locality", None)
    binder = getattr(budget, "bind_locality_resolver", None)
    if callable(resolver) and callable(binder):
        binder(lambda pid: resolver(context, pid))
        return True
    return False


def bind_host_llm_gateway(context: Any, llm: Any, get_config: Any, *, budget: Any = None, get_tuning=None) -> None:
    """Bind AstrBot host chat, rerank, and embedding providers onto SDK `LLMGateway`."""
    if budget is not None:
        bind_host_budget_locality(context, budget)
        if getattr(llm, "_budget", None) is None and callable(bind := getattr(llm, "bind_budget", None)):
            bind(budget)
    bound_budget = getattr(llm, "_budget", None) or budget
    if callable(bind_fallback := getattr(bound_budget, "bind_reply_fallback", None)):
        bind_fallback(lambda pid, umo: hp.available_reply_fallback(context, bound_budget, pid, umo))

    def _select_provider(pid: str, previous_error: BaseException | None = None) -> None:
        if not pid:
            return
        eff_budget = getattr(llm, "_budget", None) or budget
        if callable(select := getattr(eff_budget, "select_provider", None)):
            select(pid, previous_error)
        if eff_budget is not None and callable(reg := getattr(eff_budget, "register_bg_provider", None)):
            reg(pid)

    async def _chat(
        prompt: str, *, system: str = "", provider_id: str = "", umo: str = "", image_urls: list[str] | None = None, **_kw: Any
    ) -> str:
        gen = getattr(context, "llm_generate", None)
        if not callable(gen):
            raise RuntimeError("Host context has no llm_generate().")
        primary = provider_id or get_config().reply_provider
        from ..sdk.gateway import _CAPTURE
        from .host_knowledge import local_provider
        captured = _CAPTURE.get() or {}
        tuning = get_tuning() if callable(get_tuning) else {}
        managed = captured.get("owner", "chat_dynamics") in {
            "chat_dynamics", "dynamics_memory", "dynamics_world", "visual_media",
        }
        policy = (bool(tuning.get("_models_local_text")), bool(tuning.get("core_local_text")))

        def check_route():
            if not managed:
                return
            reply_route.check()
            current = get_tuning() if callable(get_tuning) else {}
            if image_urls and images_disabled(current):
                raise reply_route.StaleRoute("Image reading disabled")
            if _kw.get("pin_reply_provider") and (current.get("media_privacy_strict") or (
                _kw.get("media_evidence") and (images_disabled(current) or current.get("media_input_mode", "host") != "host")
            )):
                raise reply_route.StaleRoute("Media evidence authorization changed")
            if (captured.get("chat_generation") != getattr(llm, "chat_generation", None)
                    or policy != (bool(current.get("_models_local_text")), bool(current.get("core_local_text")))):
                raise reply_route.StaleRoute("Chat route changed before dispatch")

        def select_chat(pid, previous_error=None):
            if (trace := captured.get("service_trace")) is not None:
                actual = service_identity.service(context, pid)
                trace["actual"] = actual
                if "exclude" in trace and (not actual or actual & trace["exclude"]):
                    raise ValueError("Independent service unavailable")
            _select_provider(pid, previous_error)

        check_route()
        original = _kw.get("_reply_primary")
        active_budget = getattr(llm, "_budget", None) or budget
        if original:
            # The SDK semaphore may have delayed this request through a model plan change.
            if (not captured.get("core_text") or not active_budget
                    or active_budget.reply_fallback(original, umo) != primary):
                raise reply_route.StaleRoute("Reply fallback changed during admission")
            logger.info("Host chat using configured fallback '%s' during circuit cooldown.", primary)
        center_local = policy[0] and managed
        if center_local:
            local_endpoint(hp._find_provider_instance(context, primary), provider_id=primary,
                           capability="vision" if image_urls else "text")
        pin_local = center_local or _kw.get("pin_local_endpoint") or (
            tuning.get("core_local_text") and captured.get("core_text")
            and not any(t in umo.lower() for t in (":friendmessage:", ":privatemessage:", "private:"))
        )
        if pin_local and (not primary or not local_provider(hp._find_provider_instance(context, primary))):
            raise ValueError("Configured on-device text route unavailable")
        mode = _kw.get("group_sampling")
        if mode == "status_note" and (profiles.profile(primary) or _kw.get("local_only")):
            if not profiles.supports(primary, "text") or image_urls or _kw.get("require_vision"):
                raise ValueError("Expected local text-only status provider")
            select_chat(primary)
            llm.capture_provider_id(primary)
            resp, packed = await status_note(context, prompt, system, _kw.get("reply_trace"), provider_id=primary)
            llm.capture_raw_response(resp)
            return packed
        image_provider = hp._find_provider_instance(context, primary) if image_urls else None
        if image_urls and astra_vision.is_astra(primary, image_provider):
            if (captured.get("owner") != "chat_dynamics" or pin_local or _kw.get("local_only")
                    or not _kw.get("require_vision") or provider_id != primary):
                raise ValueError("Astra images require an authorized reply")
            provider = image_provider

            def authorize():
                if hp._find_provider_instance(context, primary) is not provider:
                    raise ValueError("Astra provider changed")
                current = get_tuning() if callable(get_tuning) else {}
                if _kw.get("vision_task") == "video_reply":
                    return group_video.authorize(umo, provider, image_urls, prompt, system, current)
                vision_route.authorize_astra(umo, provider, image_urls, prompt, system, _kw.get("vision_task"), current)
                return None

            llm.capture_provider_id(primary)
            select_chat(primary)
            try:
                answer, raw = await astra_vision.request(provider, image_urls, prompt, system,
                                                         provider_id=primary, authorize=authorize)
            except Exception as exc:
                raise RuntimeError(f"Astra vision failed ({type(exc).__name__})") from None
            llm.capture_raw_response(raw)
            return answer
        if image_urls and (profiles.profile(primary) or _kw.get("local_only") or tuning.get("vision_provider") or _kw.get("require_vision")):
            if not profiles.supports(primary, "vision") or tuning.get("vision_provider", primary) != primary:
                raise ValueError("Vision route must be local")
            if tuning.get("media_privacy_strict") or tuning.get("media_understand_reply_enabled") is False:
                raise ValueError("Vision is disabled")
            provider = image_provider
            local_endpoint(provider, vision=True, provider_id=primary)
            select_chat(primary)
            try:
                answer, raw = await native_call(provider, image_urls, prompt, system, check=not _kw.get("vision_task"))
            except Exception as exc:
                raise RuntimeError(f"Local vision failed ({type(exc).__name__})") from None
            metrics = raw.get("timings") if isinstance(raw, dict) else None
            if isinstance(metrics, dict) and isinstance(dest := _kw.get("vision_timing"), dict):
                for key in ("prompt_ms", "predicted_ms"):
                    if isinstance(value := metrics.get(key), (int, float)) and 0 <= value < 1e6:
                        dest["_vision_" + key] = round(value, 1)
            llm.capture_provider_id(primary)
            llm.capture_raw_response(raw)
            return answer
        if _kw.get("require_vision"):
            raise ValueError("Vision requires a valid image")
        if mode == "recipient" and not provider_id:
            raise ValueError("Missing recipient provider")
        if profiles.supports(primary, "structured") and mode in JSON_TASKS:
            select_chat(primary)
            llm.capture_provider_id(primary)
            resp = await structured(context, {"prompt": prompt, "system_prompt": system}, mode, _kw.get("reply_trace"), provider_id=primary)
            _check_err_response(resp)
            llm.capture_raw_response(resp)
            return _extract_reply_text(resp)
        if profiles.profile(primary) and mode in JSON_TASKS:
            raise ValueError("Missing structured capability")
        if mode == "recipient" and _kw.get("local_only"):
            raise ValueError("Missing local recipient provider")
        if mode == "recipient":
            # Only the explicitly selected classifier may receive these excerpts, never a reply fallback.
            if image_urls or not hp._find_provider_instance(context, provider_id):
                raise ValueError("Missing recipient provider")
            chain = [primary]
        elif _kw.get("local_only") or (primary != profiles.DEFAULT_ID and profiles.profile(primary)):
            if not profiles.supports(primary, "text"):
                raise ValueError("Missing local provider")
            local_endpoint(hp._find_provider_instance(context, primary), provider_id=primary)
            chain = [primary]
        elif _kw.get("pin_reply_provider"):
            astra_vision.binding(hp._find_provider_instance(context, provider_id), provider_id, capability="text")
            chain = [provider_id]
        elif pin_local or (primary == profiles.DEFAULT_ID and mode):
            chain = [primary]
        else:
            chain = await hp.resolve_chat_provider_chain(context, umo, original or primary) or [""]
            if original:
                if primary not in chain:
                    raise reply_route.StaleRoute("Selected fallback unavailable")
                chain = chain[chain.index(primary):]
        if image_urls:
            # Even legacy providers cannot forward an image to a different model on failure.
            chain = chain[:1]
            if image_support(hp._find_provider_instance(context, chain[0])) is False:
                raise RuntimeError("Provider does not support images")
        last_exc: BaseException | None = None
        may_skip = getattr(active_budget, "may_skip_circuit", None)
        for idx, cand in enumerate(chain):
            await reply_route.validate_prompt()
            check_route()
            try:
                select_chat(cand, last_exc)
            except BudgetBusyError as exc:
                if (not captured.get("core_text") or exc.reason not in {"circuit_open", "probe_busy"} or not callable(may_skip)
                        or not may_skip(cand) or idx == len(chain) - 1):
                    raise
                # select_provider has already charged the previous failed attempt.
                last_exc = None
                continue
            if isinstance(trace := _kw.get("reply_trace"), dict):
                trace["provider_id"] = cand
            if idx:
                logger.info("Host chat falling back to provider '%s'.", cand)
            if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
                cap_pid(cand)
            gen_kwargs: dict[str, Any] = {"chat_provider_id": cand, "prompt": prompt, "system_prompt": system}
            if image_urls:
                with contextlib.suppress(TypeError, ValueError):
                    sig = inspect.signature(gen)
                    if "image_urls" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                        gen_kwargs["image_urls"] = image_urls
            if image_urls and "image_urls" not in gen_kwargs:
                gen_kwargs["prompt"] += "\n[本轮没有读取图片，不能猜测画面。]"
            try:
                if isinstance(trace, dict):
                    trace.pop("sampling", None)
                resp = await gi.generate(context, gen, gen_kwargs, _kw.get("group_sampling"), trace,
                                         choice=_kw.get("autonomy_schema"))
                _check_err_response(resp)
                llm.capture_raw_response(resp)
                return _extract_reply_text(resp)
            except Exception as exc:
                if failure := auth_failure(exc):
                    # An authentication rejection is not a reason to resend the user's
                    # context to another provider or expose upstream response details.
                    logger.warning("Host generation rejected on %s (%s)", cand, failure.reason)
                    raise failure from None
                last_exc = exc
                if image_urls and "image_urls" in gen_kwargs and _is_image_bad_request(exc):
                    logger.warning("Host llm_generate rejected image payload (%s); retrying text-only.", exc)
                    gen_kwargs.pop("image_urls", None)
                    await reply_route.validate_prompt()
                    check_route()
                    try:
                        resp = await gen(**gen_kwargs)
                        _check_err_response(resp)
                        llm.capture_raw_response(resp)
                        return _extract_reply_text(resp)
                    except Exception as exc2:
                        if failure := auth_failure(exc2):
                            raise failure from None
                        last_exc = exc2
                else:
                    logger.warning("Host llm_generate failed on '%s': %s", cand, exc)
        raise last_exc if last_exc is not None else RuntimeError("Host chat failed.")

    async def _rerank(query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "") -> list[dict[str, Any]]:
        getter = getattr(context, "get_provider_by_id", None)
        cfg = get_config()
        pid = provider_id or cfg.rerank_provider
        if not callable(getter) or not pid:
            raise RuntimeError("Rerank provider is not configured.")
        if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
            cap_pid(pid)
        _select_provider(pid)
        prov = getter(pid)
        rerank_fn = getattr(prov, "rerank", None)
        if not callable(rerank_fn):
            raise RuntimeError(f"Provider '{pid}' does not support rerank().")
        # Resolve the live instance for every call. A different adapter, image
        # lookback, ordinary SDK rerank or plugin retains the original request.
        topic = ""
        topics = len(documents)
        if pid == "local_rerank" and len(documents) >= 2 and top_n == len(documents):
            with contextlib.suppress(Exception):
                if (prov.base_url == "http://astrbot-rerank-sidecar:8090" and prov.api_suffix == "/v1/rerank"
                        and prov.model == "BAAI/bge-reranker-v2-m3" and prov.provider_config.get("type") == "vllm_rerank"):
                    text = llm.topic_query()
                    if text and "[图片]" not in text and history_image_limit(text, 0) == 0:
                        topics = topic_count(documents)
                        documents = compress_topic_documents(documents)
                        topic = text
        rows = await rerank_fn(query=topic or query, documents=documents, top_n=top_n or len(documents))
        scores = [{"index": int(getattr(r, "index", 0)), "relevance_score": float(getattr(r, "relevance_score", 0.0))} for r in (rows or ())]
        if topic:
            if (len(scores) != len(documents) or {row["index"] for row in scores} != set(range(len(documents)))
                    or not all(0 <= row["relevance_score"] <= 1 for row in scores)):
                return []
            llm.confirm_rerank_sidecar(documents)
            # Ambiguous or generic text cannot reassign the conversation. The
            # router still enforces its own threshold and runner-up margin.
            discussion_scores = [s for s in scores if s["index"] < topics]
            if topics < 2 or not distinct_topic_match(topic, documents[:topics], discussion_scores):
                return [s for s in scores if s["index"] >= topics]
        return scores

    async def _embed(texts: list[str], *, provider_id: str = "", expected, check) -> list[list[float]]:
        check()
        prov = embedding_route.recheck(context, provider_id, expected)
        fn = getattr(prov, "get_embeddings", None) or getattr(prov, "embed", None)
        if not callable(fn):
            raise RuntimeError("Resolved embedding provider does not support embeddings.")
        pid = hp._provider_id_of(prov) or provider_id
        if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
            cap_pid(pid)
        _select_provider(pid)
        rows = list(await fn(texts))
        embedding_route.recheck(context, provider_id, expected)
        embedding_route.validate(rows, len(texts), expected)
        return rows

    llm.bind_chat(_chat, resolve_service=lambda pid: service_identity.service(context, pid or get_config().reply_provider))
    llm.bind_rerank(_rerank)
    llm.bind_embed(_embed, resolve_route=lambda pid: embedding_route.resolve(context, pid))
