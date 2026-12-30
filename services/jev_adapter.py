"""AstrBot DecisionProvider / System One HTTP adapter for the Jev participation decider."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..sdk.gateway import sanitize_error_text
from ..sdk.model_profiles import JEV_CLOSURE_MODEL, jev_enabled, local_url, profile
from ..sdk.usage import token_total
from .bge_context import bge_state
from .closure_confirmation import (
    _CLOSURE_NATIVE_INSTRUCTIONS,
    _confirm_jev_closure,
    _local_closure_confirmation,
)
from .decision_codec import parse_decision_answers
from .jev_vision import prepare_images

logger = logging.getLogger("chat_dynamics.jev")
CURRENT_DECISION_UMO: ContextVar[str] = ContextVar("_dynamics_decision_umo", default="")


def load_closure_jev_evaluator(
    data_dir: Path, context: Any = None
) -> Callable[[str], Awaitable[bool]] | None:
    """Read the optional independent closure evaluator without changing the main Jev provider.

    Two configurations are supported:

    * ``provider_id``: an AstrBot native decision provider (System One decision
      contract), which is the preferred native path;
    * legacy ``endpoint``/``api_key``: a raw closure endpoint.
    """
    try:
        config = json.loads((data_dir / "jev_closure.json").read_text(encoding="utf-8"))
        closure_provider_id = str(config.get("provider_id") or "").strip()
        endpoint = str(config.get("endpoint") or "")
        key = config.get("api_key", "")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        confirmation_provider_id = config.get("confirmation_provider_id")
        confirmation = (
            _local_closure_confirmation(data_dir, confirmation_provider_id)
            if confirmation_provider_id
            else None
        )
        if not closure_provider_id:
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.path != "/v1/decisions"
                or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            ):
                raise ValueError("invalid closure endpoint")
    except FileNotFoundError:
        return None
    except (OSError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        logger.warning("Ignoring invalid optional Jev closure configuration")
        return None

    if closure_provider_id:
        if context is None:
            logger.warning(
                "Ignoring optional Jev closure provider %r: AstrBot context unavailable",
                closure_provider_id,
            )
            return None

        async def evaluate_provider(text: str) -> bool:
            try:
                resolved, provider = resolve_decision_provider(context, closure_provider_id)
                if provider is None or resolved != closure_provider_id:
                    return False
                if profile(resolved) and not jev_enabled(resolved, _provider_model(provider), provider):
                    return False
                questions = {
                    "closure": {
                        "type": "choice",
                        "instructions": _CLOSURE_NATIVE_INSTRUCTIONS,
                        "criteria": {"close": "结束", "continue": "继续"},
                    }
                }
                answers = await _ask_native_decision_provider(
                    provider, {"conversation": {"text": text[:1200]}}, questions
                )
                answer = answers.get("closure") if isinstance(answers, Mapping) else None
                if not isinstance(answer, Mapping) or str(answer.get("choice") or "") != "close":
                    return False
                probabilities = answer.get("probabilities")
                try:
                    score = float(probabilities["close"]) if isinstance(probabilities, Mapping) else 0.0
                except (KeyError, TypeError, ValueError):
                    score = 0.0
                if confirmation is None:
                    return True
                async with httpx.AsyncClient(timeout=httpx.Timeout(3.5, connect=0.35), trust_env=False) as client:
                    return await _confirm_jev_closure(client, confirmation, text[:1200], score)
            except Exception as exc:
                logger.debug("Jev closure unavailable (%s)", type(exc).__name__)
                return False

        logger.info(
            "Optional local Jev closure evaluator enabled (native provider %r, confirmation=%s)",
            closure_provider_id, confirmation_provider_id or "off",
        )
        return evaluate_provider

    async def evaluate(text: str) -> bool:
        payload = {
            "model": JEV_CLOSURE_MODEL,
            "state": {"conversation": {"text": text[:1200]}},
            "questions": {"closure": {"type": "choice", "criteria": {"close": "结束", "continue": "继续"}}},
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.5, connect=0.35), trust_env=False) as client:
                response = await client.post(endpoint, json=payload, headers=headers)
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or result.get("model") != JEV_CLOSURE_MODEL or result.get("choice") != "close":
                    return False
                if result.get("requires_confirmation") or confirmation is not None:
                    return confirmation is not None and await _confirm_jev_closure(
                        client, confirmation, text[:1200], float(result["score"]),
                    )
                return True
        except (httpx.HTTPError, IndexError, KeyError, TypeError, ValueError):
            return False

    logger.info("Optional local Jev closure evaluator enabled")
    return evaluate


def _record_decision_usage(
    usage_recorder: Any,
    *,
    provider_id: str,
    model: str,
    started: float,
    usage: Mapping[str, Any] | None = None,
    ok: bool = True,
    error: str = "",
) -> None:
    if not callable(usage_recorder):
        return
    try:
        if ok and isinstance(usage, Mapping):
            in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            tot_tok, reported, source = token_total(in_tok, out_tok, usage.get("total_tokens"))
            est = False
        else:
            in_tok = out_tok = tot_tok = 0
            reported, source = None, "unknown"
            est = ok
        usage_recorder(
            {
                "plugin_id": "chat_dynamics",
                "call_type": "decision",
                "provider_id": provider_id,
                "model": model,
                "umo": CURRENT_DECISION_UMO.get(),
                "prompt_tokens": in_tok,
                "completion_tokens": out_tok,
                "total_tokens": tot_tok,
                "reported_total_tokens": reported,
                "total_source": source,
                "latency_ms": round((time.perf_counter() - started) * 1000),
                "estimated": est,
                "ok": ok,
                "error": sanitize_error_text(error, max_len=200) if error else "",
            }
        )
    except Exception:
        pass


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


@dataclass
class _FallbackBoolQuestion:
    instructions: str


@dataclass
class _FallbackChoiceQuestion:
    instructions: str
    criteria: dict[str, str]


@dataclass
class _FallbackScoreQuestion:
    instructions: str
    criteria: list[str]


def _is_decision_provider(provider: Any) -> bool:
    if provider is None:
        return False
    if bool(getattr(provider, "is_systemone_provider", False)):
        return True
    if callable(getattr(provider, "systemone_evaluate", None)) or callable(getattr(provider, "ask", None)):
        return True
    try:
        from astrbot.core.provider.provider import DecisionProvider

        return isinstance(provider, DecisionProvider)
    except ImportError:
        return False


def _extract_provider_id(provider: Any) -> str:
    meta_fn = getattr(provider, "meta", None)
    meta = meta_fn() if callable(meta_fn) else None
    pid = getattr(meta, "id", "") or getattr(provider, "id", "")
    if not pid:
        cfg = getattr(provider, "provider_config", None)
        if isinstance(cfg, dict):
            pid = cfg.get("id", "")
    return str(pid or "").strip()


def resolve_decision_provider(context: Any, provider_id: str = "") -> tuple[str, Any]:
    """Resolve explicit AstrBot DecisionProvider ID or fall back to active/first DecisionProvider."""
    if context is None:
        return "", None

    prov_mgr = getattr(context, "provider_manager", None)
    curr = getattr(prov_mgr, "curr_decision_provider_inst", None) if prov_mgr is not None else None
    candidates: list[Any] = []
    seen_ids: set[int] = set()

    def _add(item: Any) -> None:
        if item is not None and id(item) not in seen_ids and _is_decision_provider(item):
            seen_ids.add(id(item))
            candidates.append(item)

    if prov_mgr is not None:
        for item in list(getattr(prov_mgr, "decision_provider_insts", None) or ()):
            _add(item)
    get_all_dec = getattr(context, "get_all_decision_providers", None)
    if callable(get_all_dec):
        try:
            for item in list(get_all_dec() or ()):
                _add(item)
        except Exception:
            pass
    _add(curr)

    pid = (provider_id or "").strip()
    if pid:
        getter = getattr(context, "get_provider_by_id", None)
        if callable(getter):
            try:
                prov = getter(pid)
                if _is_decision_provider(prov):
                    return pid, prov
            except Exception as exc:
                logger.debug("get_provider_by_id(%s) failed: %s", pid, exc)
        for item in candidates:
            if _extract_provider_id(item) == pid:
                return pid, item

    if profile(pid):
        return "", None
    if _is_decision_provider(curr):
        return _extract_provider_id(curr) or "decision", curr
    for item in candidates:
        cfg = getattr(item, "provider_config", None)
        if not isinstance(cfg, dict) or cfg.get("enable", True):
            return _extract_provider_id(item) or "decision", item
    if candidates:
        return _extract_provider_id(candidates[0]) or "decision", candidates[0]
    return "", None


def _ensure_non_empty_state(state: Any) -> Any:
    """Prevent HTTP 400 from System One endpoints (e.g. Qianwen) that reject empty `state`."""
    if state is None:
        return {"status": "check"}
    if isinstance(state, str):
        return state if state.strip() else {"status": "check"}
    if isinstance(state, (dict, list)) and len(state) == 0:
        return {"status": "check"}
    return state


def _provider_model(provider: Any) -> str:
    model = getattr(provider, "model", None)
    if isinstance(model, str) and model.strip():
        return model.strip()
    get_m = getattr(provider, "get_model", None)
    if callable(get_m):
        try:
            val = get_m()
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass
    return ""


def _is_http_systemone_provider(provider: Any) -> bool:
    base_url = getattr(provider, "base_url", None)
    client = getattr(provider, "client", None)
    return (
        isinstance(base_url, str)
        and base_url.startswith(("http://", "https://"))
        and "/decisions" not in base_url.lower()
        and callable(getattr(client, "post", None))
        and bool(_provider_model(provider))
    )


async def _post_http_systemone_provider(
    provider: Any,
    state: Any,
    questions: dict[str, dict[str, Any]],
    *,
    provider_id: str,
    usage_recorder: Any = None,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """POST directly to an AstrBot HTTP SystemOneDecisionProvider so 2-decimal rounded probabilities validate cleanly."""
    model = _provider_model(provider)
    norm_qs: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        raw_inst = spec.get("instructions")
        inst = json.dumps(raw_inst, ensure_ascii=False, separators=(",", ":")) if isinstance(raw_inst, dict) else (" ".join(str(raw_inst or "").split()) or str(qid))
        norm_qs[qid] = {**spec, "instructions": inst}
    payload = {"model": model, "state": state, "questions": norm_qs}
    if images:
        payload["images"] = images

    started = time.perf_counter()
    resp = await provider.client.post(provider.base_url, json=payload)

    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        raw_text = getattr(resp, "text", None)
        if not isinstance(raw_text, str):
            raw_bytes = getattr(resp, "content", b"")
            raw_text = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
        snippet = " ".join(raw_text.split())[:240]
        raise RuntimeError(f"System One HTTP {status}: {snippet}" if snippet else f"System One HTTP {status}")

    body = await _maybe_await(resp.json())
    if not isinstance(body, Mapping) or not isinstance(body.get("answers"), Mapping):
        raise ValueError("System One HTTP response missing 'answers' mapping.")
    if images:
        parse_decision_answers(json.dumps({"answers": body["answers"]}, ensure_ascii=False), questions)

    usage = body.get("usage")
    _record_decision_usage(
        usage_recorder,
        provider_id=provider_id,
        model=model,
        started=started,
        usage=usage if isinstance(usage, Mapping) else None,
        ok=True,
    )
    return dict(body["answers"])


async def _ask_native_decision_provider(
    provider: Any,
    state: Any,
    questions: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Invoke AstrBot native `DecisionProvider.ask()` and convert typed answers back to dict."""
    try:
        from astrbot.core.provider.entities import (
            DecisionBooleanQuestion,
            DecisionChoiceQuestion,
            DecisionScoreQuestion,
        )
    except ImportError:
        DecisionBooleanQuestion = _FallbackBoolQuestion  # type: ignore[misc,assignment]
        DecisionChoiceQuestion = _FallbackChoiceQuestion  # type: ignore[misc,assignment]
        DecisionScoreQuestion = _FallbackScoreQuestion  # type: ignore[misc,assignment]

    typed: dict[str, Any] = {}
    singles: dict[str, str] = {}
    for qid, spec in questions.items():
        raw_inst = spec.get("instructions")
        instructions = (
            json.dumps(raw_inst, ensure_ascii=False, separators=(",", ":"))
            if isinstance(raw_inst, dict)
            else (" ".join(str(raw_inst or "").split()) or str(qid))
        )
        kind = str(spec.get("type") or "").strip().lower()
        criteria = spec.get("criteria")
        if kind == "noul":
            if criteria:
                instructions = f"{instructions} | {json.dumps(criteria, ensure_ascii=False, separators=(',', ':'))}"
            typed[qid] = DecisionBooleanQuestion(instructions=instructions)
        elif kind == "choice":
            if not isinstance(criteria, dict) or not criteria:
                raise ValueError(f"Decision choice question '{qid}' requires non-empty criteria.")
            if len(criteria) == 1:
                singles[qid] = next(iter(criteria))
                typed[qid] = DecisionBooleanQuestion(
                    instructions=f"{instructions} | {json.dumps(criteria, ensure_ascii=False, separators=(',', ':'))}"
                )
            else:
                typed[qid] = DecisionChoiceQuestion(instructions=instructions, criteria=dict(criteria))
        elif kind == "score":
            if not isinstance(criteria, list) or len(criteria) < 2:
                raise ValueError(f"Decision score question '{qid}' requires at least 2 criteria levels.")
            typed[qid] = DecisionScoreQuestion(instructions=instructions, criteria=list(criteria))
        else:
            raise ValueError(f"Unsupported decision question type '{kind}' for '{qid}'.")

    ask_fn = provider.ask
    try:
        sig = inspect.signature(ask_fn)
        accepts_retries = "request_max_retries" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_retries = True

    returned = await (ask_fn(typed, state, request_max_retries=0) if accepts_retries else ask_fn(typed, state))
    if not isinstance(returned, Mapping) or set(returned) != set(questions):
        raise ValueError("DecisionProvider.ask() returned missing or mismatched answer keys.")

    result: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        ans = returned[qid]
        kind = str(spec.get("type") or "").strip().lower()
        if qid in singles:
            prob = float(ans.probability)
            sole = singles[qid]
            result[qid] = {"type": "choice", "choice": sole, "confidence": prob, "probabilities": {sole: prob}}
        elif kind == "noul":
            result[qid] = {"type": "noul", "noul": float(ans.probability)}
        elif kind == "choice":
            raw_probs = ans.probabilities
            if not isinstance(raw_probs, Mapping):
                raise ValueError(f"DecisionChoiceAnswer for '{qid}' missing probabilities mapping.")
            result[qid] = {
                "type": "choice",
                "choice": str(ans.choice),
                "confidence": float(ans.confidence),
                "probabilities": {str(k): float(v) for k, v in raw_probs.items()},
            }
        elif kind == "score":
            raw_probs = ans.probabilities
            if not isinstance(raw_probs, Mapping):
                raise ValueError(f"DecisionScoreAnswer for '{qid}' missing probabilities mapping.")
            result[qid] = {
                "type": "score",
                "score": float(ans.score),
                "confidence": float(ans.confidence),
                "probabilities": {str(k): float(v) for k, v in raw_probs.items()},
            }
    return result


def bind_host_jev_evaluator(
    context: Any,
    decider: Any,
    get_config: Any,
    *,
    usage_recorder: Any = None,
) -> None:
    """Bind AstrBot native `DecisionProvider` / System One evaluator onto `decider`."""

    def provider_id() -> str:
        return str(getattr(decider, "decision_provider", "") or getattr(get_config(), "decision_provider", "") or "")

    decider.bind_jev_evaluator(HostJevEvaluator(context, provider_id, usage_recorder))


@dataclass(repr=False)
class HostJevEvaluator:
    """Live bindings follow the host. A replay captures only its own provider selection."""

    context: Any
    provider_id: Callable[[], str]
    usage_recorder: Any = None
    strict: bool = False
    warned_missing: set[str] = field(default_factory=set, init=False)

    def for_provider(self, pid: str, *, strict: bool) -> HostJevEvaluator:
        return HostJevEvaluator(self.context, lambda: pid, self.usage_recorder, strict)

    async def __call__(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]], *,
        invoke: Callable[[str, Callable[[], Awaitable[Any]], Any], Awaitable[Any]] | None = None,
        images: list | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any] | None:
        configured_pid = self.provider_id().strip()
        resolved_pid, provider = resolve_decision_provider(self.context, configured_pid)
        if self.strict and configured_pid and (
            resolved_pid != configured_pid or _extract_provider_id(provider) not in ("", configured_pid)
        ):
            # Never grade an explicitly different draft with the active provider.
            return None
        if configured_pid and resolved_pid != configured_pid and configured_pid not in self.warned_missing:
            self.warned_missing.add(configured_pid)
            if provider is not None:
                logger.warning(
                    "Configured decision_provider '%s' not found; falling back to active DecisionProvider '%s'.",
                    configured_pid,
                    resolved_pid,
                )
            else:
                logger.warning(
                    "Configured decision_provider '%s' not found and no active DecisionProvider is available.",
                    configured_pid,
                )
        if provider is None:
            return None

        usage_recorder = self.usage_recorder
        safe_state = _ensure_non_empty_state(state)
        model = _provider_model(provider)
        local_jev = jev_enabled(resolved_pid, model, provider)
        if profile(resolved_pid) and (not local_jev or _extract_provider_id(provider) != resolved_pid):
            return None
        if local_jev:
            safe_state = bge_state(safe_state)
        sysone_eval = getattr(provider, "systemone_evaluate", None)
        http = not callable(sysone_eval) and _is_http_systemone_provider(provider)
        if not (callable(sysone_eval) or http or callable(getattr(provider, "ask", None))):
            return None
        started = None

        async def visual_request():
            sources, thumbnails = await asyncio.wait_for(prepare_images(images), timeout=1.8)
            if not thumbnails:
                return None
            answers = await _post_http_systemone_provider(
                provider, {**safe_state, "image_sources": sources}, questions,
                provider_id=resolved_pid, usage_recorder=usage_recorder, images=thumbnails,
            )
            logger.debug("Jev visual decision completed (%d images)", len(thumbnails))
            return answers

        async def request() -> dict[str, Any] | None:
            nonlocal started
            started = time.perf_counter()
            if callable(sysone_eval):
                raw = await sysone_eval(state=safe_state, questions=questions)
                _record_decision_usage(usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=True)
                if isinstance(raw, dict) and set(raw) == {"answers"} and isinstance(raw["answers"], dict):
                    return raw["answers"]
                return raw if isinstance(raw, dict) else None
            if http:
                if (images and model.lower().startswith("jev-multimodal")
                        and local_url(provider.base_url, urlsplit(provider.base_url).port,
                                      paths=("/v1/systemone", "/systemone"), schemes=("http", "https"))):
                    try:
                        answers = await asyncio.wait_for(visual_request(), timeout=timeout * 0.75)
                        if answers is not None:
                            return answers
                    except Exception as exc:
                        logger.debug("Jev falling back to text (%s)", type(exc).__name__)
                return await _post_http_systemone_provider(
                    provider, safe_state, questions, provider_id=resolved_pid, usage_recorder=usage_recorder
                )
            ans = await _ask_native_decision_provider(provider, safe_state, questions)
            _record_decision_usage(usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=True)
            return ans

        sem = getattr(provider, "request_semaphore", None) if http else None
        if not hasattr(sem, "__aenter__"):
            sem = None
        try:
            if invoke is not None:
                return await invoke(resolved_pid, request, sem)
            if sem is not None:
                async with sem:
                    return await request()
            return await request()
        except Exception as exc:
            # An open circuit or a deadline while queued never reached the provider.
            if started is None:
                raise
            _record_decision_usage(
                usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=False, error=f"{type(exc).__name__}: {exc}"
            )
            raise
