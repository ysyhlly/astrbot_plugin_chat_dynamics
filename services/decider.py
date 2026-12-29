"""Participation decision engine (Jev / LLM switchable) backing the ``chat.decider`` slot."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager
from typing import Any

import httpx

from ..defaults import (
    ACTION_GOALS_ZH,
    DECISION_SYSTEM_PROMPT,
    DECISION_TIMEOUT_SECONDS,
    DEFAULT_CALIBRATED_AMBIENT_ENABLED,
    DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
    DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
    DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
    DEFAULT_DECISION_PROMPT,
    DEFAULT_JOIN_FLOOR,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_NAME_REPLY_THRESHOLD,
    DEFAULT_QUOTE_REPLY_THRESHOLD,
    PRESENCE_THRESHOLDS,
)
from ..models import DecisionInput, ParticipationDecision
from ..sdk import LLMGateway
from .budget import AgentBudgetScheduler, BudgetBusyError
from .debounce import IncompletenessDetector
from .decision_codec import (
    build_decision_questions,
    build_decision_state,
    is_substantive_ambient_text,
    map_answers_to_decision,
    parse_decision_answers,
    sanitize_error_detail,
)
from .jev_adapter import CURRENT_DECISION_UMO, HostJevEvaluator
from .topic_state import stop_reply

logger = logging.getLogger("chat_dynamics.decider")
_INCOMPLETE_DETECTOR = IncompletenessDetector()

_STOP_RE = re.compile(
    r"^(?:请|先|别再|你|机器人|bot|hey\s+)?(?:闭嘴|别说话了?|安静点|安静一下|停一下|别回了|别聊了|不要说了|"
    r"\b(?:stop(?:\s+(?:talking|it|now))?|shut\s+up|be\s+quiet)\b)[。!！~～.\s]*$",
    re.IGNORECASE,
)
_TRIVIAL_CHATTER_RE = re.compile(r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|草+|\+1|[~～?？!！.\s]+)$", re.IGNORECASE)

_EXPLICIT_CLOSURE_RE = re.compile(
    r"(?:(?:好嘞|行|好|好的|知道了|嗯|也是|说得也是)[，, ]*(?:那[，, ]*)?)?"
    r"(?:我?(?:就)?(?:先)?(?:去试(?:试|一下)|按你说的(?:先)?试(?:试|一下)|试试|去睡了|睡了|下了|去忙了)"
    r"|(?:这下|已经|终于)?(?:搞定了|解决了|弄好了|修好了)|晚安)"
    r"(?:[，, ]*(?:明(?:天|早)(?:起来)?再(?:改|看|聊|弄)|谢了|谢谢|谢啦|晚安))*"
    r"[。！!～~. ]*"
)
_CORRECTION_PREFIX = r"(?:(?:好吧|好了|行吧|算了)[，, ]*)?(?:请\s*)?"
_CORRECTION_END = r"[了啦吧啊哦喵]*[。！!~～. ]*"
_PRIVATE_TOPIC_CLOSE_RE = re.compile(
    _CORRECTION_PREFIX
    + r"(?:别|不要)(?:再)?(?:纠结|提|聊|说)(?:上面|之前|前面|刚才|这个|那个|这件事|那件事|这个话题|那个话题)?的?"
    + _CORRECTION_END
)
_PRIVATE_CORRECTION_RE = re.compile(
    _CORRECTION_PREFIX
    + r"(?:"
    r"(?:不用|不需要|别|不要)(?:再)?(?:描述|复述|讲解)(?:(?:这个|那个|这张|那张)?(?:图片|照片|表情包|这图|那图|图))?"
    r"|(?:还|别|不要|不许)(?:再)?顶嘴"
    r")"
    + _CORRECTION_END
)
PRIVATE_BOUNDARY_BACKEND = "builtin:private_boundary"
JevEvaluator = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any] | None]]

__all__ = [
    "BuiltinParticipationDecider",
    "JevEvaluator",
    "build_decision_questions",
    "build_decision_state",
    "map_answers_to_decision",
    "parse_decision_answers",
    "sanitize_error_detail",
]


def _should_check_direct_completion(text: str) -> bool:
    """Fast smart gate: trigger completion check only for bare image, incomplete cues, or tiny ambiguous fragments."""
    clean = (text or "").strip()
    if not clean or _TRIVIAL_CHATTER_RE.match(clean):
        return False
    if clean == "[图片]" or _INCOMPLETE_DETECTOR.is_incomplete(clean):
        return True
    return len(clean) <= 8 and clean[-1] not in "?？!！。;；."


def _is_addressed_closure(inp: DecisionInput, text: str) -> bool:
    if inp.is_private or not (
        inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention or inp.ongoing_bot_thread
    ):
        return False
    for name in inp.bot_names:
        name = name.strip()
        if not name:
            continue
        text = re.sub(rf"^@?{re.escape(name)}[，,:： ]+", "", text)
        text = re.sub(rf"(?<=谢啦|谢谢|晚安)@?{re.escape(name)}[。！!～~. ]*$", "", text)
    return bool(_EXPLICIT_CLOSURE_RE.fullmatch(text))


def private_topic_closed(text: str) -> bool:
    return bool(_PRIVATE_TOPIC_CLOSE_RE.fullmatch(text.strip()))


def private_boundary_decision(text: str, msg_id: str) -> ParticipationDecision | None:
    """Classify explicit private-chat boundaries from the speaker's own message."""
    text = text.strip()
    if _STOP_RE.fullmatch(text):
        return ParticipationDecision(
            False, "ignore", "disengaging", "brief", "boundary_or_sensitive",
            1.0, 0.0, msg_id, PRIVATE_BOUNDARY_BACKEND, ACTION_GOALS_ZH["ignore"],
        )
    if private_topic_closed(text) or _PRIVATE_CORRECTION_RE.fullmatch(text):
        return ParticipationDecision(
            True, "close", "disengaging", "brief", "boundary_or_sensitive",
            1.0, 1.0, msg_id, PRIVATE_BOUNDARY_BACKEND, ACTION_GOALS_ZH["close"],
        )
    return None


class BuiltinParticipationDecider:
    """Builtin ``chat.decider`` slot provider supporting switchable Jev & LLM backends."""

    def __init__(
        self,
        llm: LLMGateway,
        *,
        backend: str = "jev",
        decision_provider: str = "",
        decision_llm_provider: str = "",
        timeout: float = DECISION_TIMEOUT_SECONDS,
        reply_probability_threshold: float = 70.0,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        quote_reply_threshold: float = 40.0,
        name_reply_threshold: float = 45.0,
        semantic_completion_enabled: bool = True,
        decision_prompt: str = DEFAULT_DECISION_PROMPT,
        jev_evaluator: JevEvaluator | None = None,
        calibrated_ambient_enabled: bool = DEFAULT_CALIBRATED_AMBIENT_ENABLED,
        calibrated_ambient_lively_floor: float = DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
        calibrated_ambient_sensible_floor: float = DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
        calibrated_ambient_quote_penalty: float = DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
    ) -> None:
        self.llm = llm
        self.backend = backend
        self.decision_provider = decision_provider
        self.decision_llm_provider = decision_llm_provider
        self.timeout = max(1.0, float(timeout))
        self.reply_probability_threshold = max(0.0, min(100.0, float(reply_probability_threshold)))
        self.min_confidence = max(0.1, min(0.99, float(min_confidence)))
        self.quote_reply_threshold = max(0.0, min(100.0, float(quote_reply_threshold)))
        self.name_reply_threshold = max(0.0, min(100.0, float(name_reply_threshold)))
        self.semantic_completion_enabled = bool(semantic_completion_enabled)
        self.decision_prompt = decision_prompt or DEFAULT_DECISION_PROMPT
        self.calibrated_ambient_enabled = bool(calibrated_ambient_enabled)
        self.calibrated_ambient_lively_floor = max(0.05, min(0.95, float(calibrated_ambient_lively_floor)))
        self.calibrated_ambient_sensible_floor = max(0.05, min(0.95, float(calibrated_ambient_sensible_floor)))
        self.calibrated_ambient_quote_penalty = max(0.0, min(0.30, float(calibrated_ambient_quote_penalty)))
        self._jev_evaluator = jev_evaluator
        # Only use the circuit, never the gateway's admission queue or its shared provider state.
        # Each replay gets a fresh decider, independent of live availability.
        self._jev_circuit = AgentBudgetScheduler(circuit_threshold=2, circuit_base_cooldown=30, circuit_max_cooldown=120)
        self._closure_jev_evaluator: Callable[[str], Awaitable[bool]] | None = None

    def configure(
        self,
        *,
        backend: str | None = None,
        decision_provider: str | None = None,
        decision_llm_provider: str | None = None,
        timeout: float | None = None,
        reply_probability_threshold: float | None = None,
        min_confidence: float | None = None,
        quote_reply_threshold: float | None = None,
        name_reply_threshold: float | None = None,
        semantic_completion_enabled: bool | None = None,
        decision_prompt: str | None = None,
        calibrated_ambient_enabled: bool | None = None,
        calibrated_ambient_lively_floor: float | None = None,
        calibrated_ambient_sensible_floor: float | None = None,
        calibrated_ambient_quote_penalty: float | None = None,
    ) -> None:
        if backend is not None:
            self.backend = backend if backend in {"jev", "llm"} else "jev"
        if decision_provider is not None:
            self.decision_provider = str(decision_provider or "").strip()
        if decision_llm_provider is not None:
            self.decision_llm_provider = str(decision_llm_provider or "").strip()
        if timeout is not None:
            self.timeout = max(1.0, min(30.0, float(timeout)))
        if reply_probability_threshold is not None:
            self.reply_probability_threshold = max(0.0, min(100.0, float(reply_probability_threshold)))
        if min_confidence is not None:
            self.min_confidence = max(0.1, min(0.99, float(min_confidence)))
        if quote_reply_threshold is not None:
            self.quote_reply_threshold = max(0.0, min(100.0, float(quote_reply_threshold)))
        if name_reply_threshold is not None:
            self.name_reply_threshold = max(0.0, min(100.0, float(name_reply_threshold)))
        if semantic_completion_enabled is not None:
            self.semantic_completion_enabled = bool(semantic_completion_enabled)
        if decision_prompt is not None:
            clean = str(decision_prompt or "").strip()
            self.decision_prompt = clean[:4000] if clean else DEFAULT_DECISION_PROMPT
        if calibrated_ambient_enabled is not None:
            self.calibrated_ambient_enabled = bool(calibrated_ambient_enabled)
        if calibrated_ambient_lively_floor is not None:
            self.calibrated_ambient_lively_floor = max(0.05, min(0.95, float(calibrated_ambient_lively_floor)))
        if calibrated_ambient_sensible_floor is not None:
            self.calibrated_ambient_sensible_floor = max(0.05, min(0.95, float(calibrated_ambient_sensible_floor)))
        if calibrated_ambient_quote_penalty is not None:
            self.calibrated_ambient_quote_penalty = max(0.0, min(0.30, float(calibrated_ambient_quote_penalty)))

    def configure_from_mapping(self, cfg: dict[str, Any], default_backend: str) -> None:
        """Resolve the same participation settings for a live scheduler or a replay side."""
        backend = str(cfg.get("participation_backend") or default_backend)
        timeout = float(cfg.get("jev_timeout" if backend == "jev" else "decision_llm_timeout", 6.0))
        self.configure(
            backend=backend,
            decision_provider=str(cfg.get("decision_provider") or ""),
            decision_llm_provider=str(cfg.get("decision_llm_provider") or ""),
            timeout=min(timeout, float(cfg.get("decision_timeout", 8.0))),
            reply_probability_threshold=float(cfg.get("reply_probability_threshold", 70.0)),
            min_confidence=float(cfg.get("jev_min_confidence", DEFAULT_MIN_CONFIDENCE)),
            quote_reply_threshold=float(cfg.get("quote_reply_threshold", DEFAULT_QUOTE_REPLY_THRESHOLD)),
            name_reply_threshold=float(cfg.get("name_reply_threshold", DEFAULT_NAME_REPLY_THRESHOLD)),
            semantic_completion_enabled=bool(cfg.get("semantic_completion_enabled", True)),
            decision_prompt=str(cfg.get("decision_prompt") or ""),
            calibrated_ambient_enabled=bool(cfg.get("calibrated_ambient_enabled", DEFAULT_CALIBRATED_AMBIENT_ENABLED)),
            calibrated_ambient_lively_floor=float(cfg.get("calibrated_ambient_lively_floor", DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR)),
            calibrated_ambient_sensible_floor=float(cfg.get("calibrated_ambient_sensible_floor", DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR)),
            calibrated_ambient_quote_penalty=float(cfg.get("calibrated_ambient_quote_penalty", DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY)),
        )

    def for_replay(self, cfg: dict[str, Any]) -> BuiltinParticipationDecider:
        judge = BuiltinParticipationDecider(self.llm)
        judge.configure_from_mapping(cfg, self.backend)
        changed = judge.decision_provider != self.decision_provider
        evaluator = self._jev_evaluator
        if isinstance(evaluator, HostJevEvaluator):
            judge.bind_jev_evaluator(evaluator.for_provider(judge.decision_provider, strict=changed))
        elif not changed:
            # A custom evaluator has no contract for selecting another host provider.
            judge.bind_jev_evaluator(evaluator)
        return judge

    def bind_jev_evaluator(self, fn: JevEvaluator | None) -> None:
        self._jev_evaluator = fn

    def bind_closure_jev_evaluator(self, fn: Callable[[str], Awaitable[bool]] | None) -> None:
        self._closure_jev_evaluator = fn

    async def __call__(self, inp: DecisionInput) -> ParticipationDecision:
        return await self.decide(inp)

    async def decide(self, inp: DecisionInput) -> ParticipationDecision:
        text = (inp.text or "").strip()
        if not text:
            return ParticipationDecision(False, "ignore", "observing", "brief", "low_value_chatter", 1.0, 0.0, inp.msg_id, "builtin:rule")

        if not inp.is_private and (_STOP_RE.match(text) or stop_reply(text)):
            return ParticipationDecision(
                False, "ignore", "disengaging", "brief", "boundary_or_sensitive",
                0.95, 0.05, inp.msg_id, "builtin:rule", ACTION_GOALS_ZH["ignore"],
            )

        if _is_addressed_closure(inp, text):
            return ParticipationDecision(
                True, "close", "disengaging", "brief", "social_signal",
                1.0, 1.0, inp.msg_id, "builtin:closure", ACTION_GOALS_ZH["close"],
            )

        if (
            self._closure_jev_evaluator is not None and not inp.is_private
            and (inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention or inp.ongoing_bot_thread)
            and (inp.routing.bot_is_addressee or inp.explicit_mention or inp.explicit_reply_to_bot)
            and "?" not in text and "？" not in text
            and await self._closure_jev_evaluator(text)
        ):
            return ParticipationDecision(
                True, "close", "disengaging", "brief", "social_signal",
                1.0, 1.0, inp.msg_id, "builtin:jev_closure", ACTION_GOALS_ZH["close"],
            )

        if inp.is_private or inp.explicit_mention:
            if (
                self.semantic_completion_enabled
                and not getattr(inp, "force_complete", False)
                and _should_check_direct_completion(text)
            ):
                if (wait_dec := await self._check_direct_completion(inp)) is not None:
                    return wait_dec
            is_q = "?" in text or "？" in text
            return ParticipationDecision(
                True, "reply", "focused" if is_q else "casual", "normal",
                "addressed_question" if is_q else "addressed_request",
                1.0, 1.0, inp.msg_id, "builtin:direct", ACTION_GOALS_ZH["reply"],
            )

        if inp.presence_knob == "ghost" and not inp.explicit_reply_to_bot:
            return ParticipationDecision(
                False, "ignore", "observing", "brief", "low_value_chatter",
                0.95, 0.05, inp.msg_id, "builtin:ghost", ACTION_GOALS_ZH["ignore"],
            )

        if not inp.explicit_reply_to_bot and _TRIVIAL_CHATTER_RE.match(text):
            return ParticipationDecision(
                False, "ignore", "observing", "brief", "low_value_chatter",
                0.90, 0.10, inp.msg_id, "builtin:rule", ACTION_GOALS_ZH["ignore"],
            )

        if inp.routing.addressee_ids and not inp.routing.bot_is_addressee and inp.routing.addressee_confidence >= 0.85:
            allow_lively_quote = (
                inp.routing.reason == "rule_explicit_quote"
                and inp.presence_knob == "lively"
                and is_substantive_ambient_text(text, min_chars=6)
            )
            if not allow_lively_quote:
                return ParticipationDecision(
                    False, "ignore", "observing", "brief", "other_recipient",
                    inp.routing.addressee_confidence, 0.10, inp.msg_id, "builtin:rule", ACTION_GOALS_ZH["ignore"],
                )

        questions = build_decision_questions(
            include_completion=self.semantic_completion_enabled and not getattr(inp, "force_complete", False)
        )
        state = build_decision_state(inp, decision_prompt=self.decision_prompt)

        decision: ParticipationDecision | None = None
        fallback_reason = ""
        if self.backend == "jev":
            if self._jev_evaluator is not None:
                decision = await self._run_jev(state, questions, inp)
                if decision is None:
                    fallback_reason = "jev_failed_fallback"
        elif self.backend == "llm":
            decision = await self._run_llm(state, questions, inp, provider_id=self.decision_llm_provider)
            if decision is None:
                fallback_reason = "llm_failed_fallback"

        if decision is not None:
            return decision
        return self._heuristic_fallback(inp, failure_reason=fallback_reason)

    async def _check_direct_completion(self, inp: DecisionInput) -> ParticipationDecision | None:
        """Ask the decision backend only whether a private/@bot turn finished speaking (fail-open)."""
        questions = build_decision_questions(completion_only=True)
        state = build_decision_state(inp, decision_prompt=self.decision_prompt)
        validated: dict[str, dict[str, Any]] | None = None
        backend = "builtin:jev"
        try:
            if self.backend == "jev" and self._jev_evaluator is not None:
                raw_ans = await self._evaluate_jev(inp.umo, state, questions)
                if isinstance(raw_ans, dict):
                    validated = parse_decision_answers(json.dumps({"answers": raw_ans}, ensure_ascii=False), questions)
            elif self.backend == "llm":
                payload = json.dumps({"state": state, "questions": questions}, ensure_ascii=False, separators=(",", ":"))
                raw = await self.llm.chat(payload, system=DECISION_SYSTEM_PROMPT, provider_id=self.decision_llm_provider, timeout=self.timeout, umo=inp.umo, call_type="decision")
                validated, backend = parse_decision_answers(raw, questions), "builtin:llm"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Direct completion check skipped (%s); proceeding immediately.", sanitize_error_detail(exc))
            return None
        if not validated or "completion" not in validated:
            return None
        comp = validated["completion"]
        if str(comp["choice"]) == "wait" and float(comp["confidence"]) >= max(0.50, self.min_confidence):
            return ParticipationDecision(
                should_reply=False, action="wait", state="observing", length="brief",
                reason="waiting_for_completion", confidence=float(comp["confidence"]), join_probability=1.0,
                target_msg_id=inp.msg_id, backend=f"{backend}:completion", goal=ACTION_GOALS_ZH["wait"],
                wait_for_completion=True,
            )
        return None

    def _effective_floors(self, inp: DecisionInput) -> tuple[float, float]:
        thresholds = PRESENCE_THRESHOLDS.get(inp.presence_knob, PRESENCE_THRESHOLDS["sensible"])
        prob_delta = (self.reply_probability_threshold / 100.0) - DEFAULT_JOIN_FLOOR
        eff_prob = max(0.05, min(0.99, thresholds["join_floor"] + prob_delta))
        conf_delta = self.min_confidence - DEFAULT_MIN_CONFIDENCE
        eff_conf = max(0.10, min(0.99, thresholds["min_confidence"] + conf_delta))

        ongoing = bool(getattr(inp, "ongoing_bot_thread", False) or getattr(inp.routing, "ongoing_bot_thread", False))
        if inp.explicit_reply_to_bot:
            eff_prob = max(0.05, min(0.99, self.quote_reply_threshold / 100.0))
            eff_conf = max(0.30, min(eff_conf - 0.12, eff_prob * 0.85))
        elif inp.vocative_mention:
            eff_prob = max(0.05, min(0.99, self.name_reply_threshold / 100.0))
            eff_conf = max(0.32, min(eff_conf - 0.10, eff_prob * 0.85))
        elif ongoing:
            eff_prob = max(0.05, min(eff_prob, 0.50))
            eff_conf = max(0.32, eff_conf - 0.08)
        else:
            j_delta = float(getattr(inp, "homeostatic_join_delta", 0.0) or 0.0)
            c_delta = float(getattr(inp, "homeostatic_conf_delta", 0.0) or 0.0)
            if j_delta:
                eff_prob = max(0.25, min(0.95, eff_prob + j_delta))
            if c_delta:
                eff_conf = max(0.30, min(0.95, eff_conf + c_delta))
        return eff_prob, eff_conf

    @contextmanager
    def _jev_transport(self, provider_id: str) -> Iterator[None]:
        """Only transient transport failures should trip Jev's circuit."""
        try:
            with self._jev_circuit.provider_circuit(provider_id):
                try:
                    yield
                    return
                except (BudgetBusyError, asyncio.TimeoutError, TimeoutError, ConnectionError,
                        httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                    raise
                except Exception as exc:
                    # A rejected request or malformed answer breaks the transport failure streak.
                    error = exc
        except BudgetBusyError as exc:
            logger.debug("Jev skipped for %s (%s), using local decision", provider_id, exc)
            raise
        except Exception:
            if self._jev_circuit.is_circuit_open(provider_id):
                status = self._jev_circuit.snapshot()["open_circuits"].get(provider_id, {})
                logger.warning("Jev backoff for %s after %s failures, next probe in %ss",
                               provider_id, status.get("failures"), status.get("remaining_seconds"))
            raise
        raise error

    async def _invoke_jev(self, provider_id: str, request: Callable[[], Awaitable[Any]], sem: Any = None) -> Any:
        dispatched = False

        async def admitted() -> Any:
            nonlocal dispatched
            if sem is not None:
                await slots.enter_async_context(sem)
                # A different room may have opened the circuit while this call was queued.
                self._jev_circuit.select_provider(provider_id)
            dispatched = True
            return await request()

        # Settle the circuit before releasing the HTTP slot, including on Python 3.10
        # where wait_for runs the request in a child task. Cancellation releases a probe.
        async with AsyncExitStack() as slots:
            with self._jev_transport(provider_id):
                try:
                    return await asyncio.wait_for(admitted(), timeout=self.timeout)
                except (asyncio.TimeoutError, TimeoutError) as exc:
                    if not dispatched:
                        raise BudgetBusyError("Jev provider queue timeout", reason="queue_timeout") from exc
                    raise

    async def _evaluate_jev(self, umo: str, state: dict[str, Any], questions: dict[str, Any]) -> Any:
        evaluator = self._jev_evaluator
        assert evaluator is not None
        safe_state = state or {"status": "check"}
        token = CURRENT_DECISION_UMO.set(umo)
        try:
            if isinstance(evaluator, HostJevEvaluator):
                return await evaluator(safe_state, questions, invoke=self._invoke_jev)
            return await self._invoke_jev(self.decision_provider or "custom", lambda: evaluator(safe_state, questions))
        finally:
            CURRENT_DECISION_UMO.reset(token)

    async def _run_jev(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]], inp: DecisionInput
    ) -> ParticipationDecision | None:
        try:
            raw_answers = await self._evaluate_jev(inp.umo, state, questions)
            if not isinstance(raw_answers, dict):
                return None
            validated = parse_decision_answers(json.dumps({"answers": raw_answers}, ensure_ascii=False), questions)
            eff_prob, eff_conf = self._effective_floors(inp)
            return map_answers_to_decision(
                validated, inp, backend="builtin:jev", join_floor=eff_prob, min_confidence=eff_conf,
                calibrated_ambient_enabled=self.calibrated_ambient_enabled,
                calibrated_ambient_lively_floor=self.calibrated_ambient_lively_floor,
                calibrated_ambient_sensible_floor=self.calibrated_ambient_sensible_floor,
                calibrated_ambient_quote_penalty=self.calibrated_ambient_quote_penalty,
            )
        except asyncio.CancelledError:
            raise
        except BudgetBusyError as exc:
            reason = "jev_backoff" if exc.reason in {"circuit_open", "probe_busy"} else "jev_busy"
            return self._heuristic_fallback(inp, failure_reason=reason)
        except Exception as exc:
            logger.warning("Jev decider failed (%s: %s); falling back conservatively.", type(exc).__name__, sanitize_error_detail(exc))
            return None

    async def _run_llm(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]], inp: DecisionInput, *, provider_id: str | None = None
    ) -> ParticipationDecision | None:
        payload = json.dumps({"state": state, "questions": questions}, ensure_ascii=False, separators=(",", ":"))
        pid = self.decision_llm_provider if provider_id is None else provider_id
        try:
            raw = await self.llm.chat(
                payload, system=DECISION_SYSTEM_PROMPT, provider_id=pid, timeout=self.timeout, umo=inp.umo, call_type="decision",
            )
            validated = parse_decision_answers(raw, questions)
            eff_prob, eff_conf = self._effective_floors(inp)
            return map_answers_to_decision(
                validated, inp, backend="builtin:llm", join_floor=eff_prob, min_confidence=eff_conf,
                calibrated_ambient_enabled=self.calibrated_ambient_enabled,
                calibrated_ambient_lively_floor=self.calibrated_ambient_lively_floor,
                calibrated_ambient_sensible_floor=self.calibrated_ambient_sensible_floor,
                calibrated_ambient_quote_penalty=self.calibrated_ambient_quote_penalty,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("LLM decider unavailable/invalid (%s: %s); falling back conservatively.", type(exc).__name__, sanitize_error_detail(exc))
            return None

    def _heuristic_fallback(self, inp: DecisionInput, *, failure_reason: str = "") -> ParticipationDecision:
        if inp.explicit_reply_to_bot:
            return ParticipationDecision(
                should_reply=True, action="reply", state="casual", length="normal",
                reason="ongoing_thread", confidence=0.80, join_probability=0.85,
                target_msg_id=inp.msg_id, backend="builtin:fallback", goal=ACTION_GOALS_ZH["reply"],
            )
        ongoing = bool(getattr(inp, "ongoing_bot_thread", False) or getattr(inp.routing, "ongoing_bot_thread", False))
        if inp.vocative_mention or ongoing:
            r_conf = float(inp.routing.addressee_confidence or 0.0)
            if r_conf == 0.0 or r_conf >= 0.65:
                return ParticipationDecision(
                    should_reply=True, action="reply", state="casual", length="normal",
                    reason="addressed_request" if inp.vocative_mention else "ongoing_thread",
                    confidence=max(0.65, r_conf), join_probability=0.78 if inp.vocative_mention else 0.72,
                    target_msg_id=inp.msg_id, backend="builtin:fallback", goal=ACTION_GOALS_ZH["reply"],
                )
        if inp.routing.bot_is_addressee and inp.routing.addressee_confidence >= DEFAULT_MIN_CONFIDENCE:
            return ParticipationDecision(
                should_reply=True, action="reply", state="casual", length="normal",
                reason="ongoing_thread", confidence=inp.routing.addressee_confidence, join_probability=0.75,
                target_msg_id=inp.msg_id, backend="builtin:fallback", goal=ACTION_GOALS_ZH["reply"],
            )
        return ParticipationDecision(
            should_reply=False, action="ignore", state="observing", length="brief",
            reason=failure_reason or "low_value_chatter", confidence=0.70, join_probability=0.20,
            target_msg_id=inp.msg_id, backend="builtin:fallback", goal=ACTION_GOALS_ZH["ignore"],
        )
