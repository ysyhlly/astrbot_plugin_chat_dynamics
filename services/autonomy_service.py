"""Core autonomy loop: persona-level cycles, gated decisions, delivery and outcomes."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from typing import Any

from .. import defaults as d
from .. import scope
from ..sdk import estimate_tokens
from ..store.autonomy_store import AutonomyRepository
from . import (
    agency_context,
    autonomy_actions,
    autonomy_feedback,
    autonomy_interest,
    autonomy_life,
    autonomy_receipts,
    growth_context,
    growth_health,
)
from . import autonomy_postscript as postscript
from .autonomy_choices import choice_format
from .autonomy_decision import build_decision_prompt, parse_decision
from .autonomy_delivery import check_cue, draft_and_send, new_intent
from .autonomy_gate import candidate_groups, choice_id, group_for_intent, intent_allows_group, select_group
from .budget import BackgroundPreemptedError, BudgetBusyError
from .growth_cycle import GrowthCycle
from .growth_planning import HOW, WANT
from .growth_review import REVIEW

logger = logging.getLogger("chat_dynamics.autonomy")

WORLD_STATE_PATH = "/api/dynamics/world/autonomy/state"
WORLD_INTENTS_PATH = "/api/dynamics/world/autonomy/intents"
MEMORY_CANDIDATES_PATH = "/api/dynamics/memory/autonomy/candidates"
WORLD_THREADS_PATH = "/api/dynamics/world/autonomy/threads"
WORLD_INTERESTS_PATH = "/api/dynamics/world/horizons/interests"
WORLD_HORIZONS_NOTES_PATH = "/api/dynamics/world/horizons/notes"
_MAX_CUES_PER_GROUP = 3


class AutonomyService:
    """Owns the persona-level autonomy cycle. No await is added to the normal reply hot path."""

    def __init__(self, scheduler: Any, *, handle: Any = None) -> None:
        self.scheduler = scheduler
        self.store = scheduler.store
        self.repo = AutonomyRepository(self.store)
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_prune = 0.0
        self._worker: asyncio.Task[None] | None = None
        self._handle = handle
        self._postscripts: dict[str, dict[str, Any]] = {}
        self.pending_stops: dict[tuple[str, str], dict[tuple[str, str], float]] = {}
        self._interest_seen: dict[tuple[str, str, str], float] = {}
        if handle is not None:
            handle.on("after_reply_sent", lambda event: postscript.on_reply_sent(self, event), priority=75)
            if hasattr(handle, "use"):
                handle.use("before_decision_context", lambda t: agency_context.before_decision(self, t), priority=32)
                handle.use("before_reply_context", lambda ctx: autonomy_life.reply_context(self, ctx), priority=31)
                handle.use("before_reply_context", lambda ctx: growth_context.reply_context(self, ctx), priority=32)

    @property
    def tuning(self) -> dict[str, Any]:
        return self.scheduler.runtime_tuning

    def mode(self) -> str:
        raw = str(self.tuning.get("autonomy_mode") or d.DEFAULT_AUTONOMY_MODE).strip().lower()
        return raw if raw in {"off", "shadow", "live"} else "off"

    def _provider_id(self, *, speak: bool) -> str:
        pid = str(self.tuning.get("autonomy_provider_id") or "").strip()
        if pid:
            return pid
        if speak:
            try:
                return str(self.scheduler.resolve_reply_provider_id(is_private=False) or self.scheduler.config.reply_provider or "")
            except Exception:
                return str(self.scheduler.config.reply_provider or "")
        return str(getattr(self.scheduler.config, "decision_llm_provider", "") or self.scheduler.config.reply_provider or "")

    def _schedule_next(self, persona_id: str, now: float, *, ran: bool = False) -> None:
        lo = max(1.0, float(self.tuning.get("autonomy_interval_min_minutes", d.DEFAULT_AUTONOMY_INTERVAL_MIN_MINUTES)))
        hi = max(lo, float(self.tuning.get("autonomy_interval_max_minutes", d.DEFAULT_AUTONOMY_INTERVAL_MAX_MINUTES)))
        delay = random.uniform(lo, hi) * 60.0
        prev = self.repo.runtime(persona_id)
        self.repo.set_runtime(
            persona_id, next_due_at=now + delay,
            last_cycle_at=(now if ran else float(prev.get("last_cycle_at") or 0.0)), now=now,
        )

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        panel = self.scheduler.hub.panel
        try:
            if panel.resolve_route(method, path) is None:
                return None
            return await panel.dispatch(method, path, **kwargs)
        except Exception as exc:  # fail-open: missing extension / hot reload must never break the loop
            logger.debug("Autonomy bridge %s %s failed: %s", method, path, exc)
            return None

    async def _get_world_state(self, persona_id: str) -> dict[str, Any] | None:
        res = await self._call("GET", WORLD_STATE_PATH, params={"persona_id": persona_id})
        if isinstance(res, dict) and res.get("ok"):
            data = res.get("data")
            return data if isinstance(data, dict) else None
        return None

    async def _list_intents(self, persona_id: str) -> list[dict[str, Any]]:
        return await autonomy_receipts.list_candidates(self, persona_id)

    async def _list_interests(self, persona_id: str) -> list[dict[str, Any]]:
        res = await self._call("GET", WORLD_INTERESTS_PATH, params={"persona_id": persona_id})
        if not isinstance(res, dict) or not res.get("ok"):
            return []
        items = (res.get("data") or {}).get("items") or []
        out: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            topic = str(it.get("topic") or "").strip()
            if not topic or str(it.get("summary") or "").startswith("群聊里反复出现的闲谈"):
                continue
            try:
                heat = float(it.get("decayed_heat") if it.get("decayed_heat") is not None else it.get("heat_score") or 0.0)
            except (TypeError, ValueError):
                heat = 0.0
            if heat <= 0.05:
                continue
            out.append({"topic": topic[:80], "summary": str(it.get("summary") or "")[:160], "decayed_heat": round(heat, 3)})
        out.sort(key=lambda x: (-x["decayed_heat"], x["topic"]))
        return out[:8]

    async def _list_threads(self, persona_id: str) -> list[dict[str, Any]]:
        res = await self._call("GET", WORLD_THREADS_PATH, params={"persona_id": persona_id, "status": "active", "limit": 20, "readable": True})
        if not isinstance(res, dict) or not res.get("ok"):
            return []
        items = (res.get("data") or {}).get("items") or []
        return [it for it in items if isinstance(it, dict)][:12]

    def _eligible_intents(self, intents: list[dict[str, Any]], groups: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for it in intents:
            if it.get("source") == "life_action":
                if not autonomy_life.sharing(self):
                    continue
                it = autonomy_life.scope_offer(self, it, now)
            if it.get("status") not in {"pending", "deferred"} or not it.get("intent_id"):
                continue
            if it.get("source") == "postscript" or it.get("kind") == "postscript":
                continue
            if float(it.get("expires_at") or 0.0) and float(it["expires_at"]) <= now:
                continue
            if str(it.get("status") or "") == "deferred" and float(it.get("next_consider_after") or 0.0) > now:
                continue
            if not any(intent_allows_group(it, umo=g["umo"], group_id=g["group_id"]) for g in groups):
                continue
            out.append(it)
        out.sort(key=lambda x: (-float(x.get("heat") or 0.0), -float(x.get("created_at") or 0.0)))
        # Avoid letting ten follow-ups crowd out every other kind of thought.
        first = []
        for it in out:
            if all(prev.get("source") != it.get("source") for prev in first):
                first.append(it)
        return (first + [it for it in out if it not in first])[:10]

    async def _sync_memory_cues(self, persona_id: str, groups: list[dict[str, Any]], now: float,
                                *, mode: str) -> list[dict[str, Any]]:
        samples = []
        for g in groups:
            res = await self._call("GET", MEMORY_CANDIDATES_PATH, params={"umo": g["umo"], "persona_id": persona_id, "limit": _MAX_CUES_PER_GROUP})
            items = (res or {}).get("items") if isinstance(res, dict) else None
            if not isinstance(items, list):
                continue
            for cue in items[: _MAX_CUES_PER_GROUP]:
                if not isinstance(cue, dict) or not str(cue.get("summary") or "").strip():
                    continue
                ttl = max(60.0, float(cue.get("expires_at") or 0.0) - now)
                if cue.get("umo") != g["umo"] or not cue.get("cue_id") or cue.get("persona_id") not in ("", persona_id):
                    continue
                seed = {
                    "action": "create", "persona_id": persona_id, "kind": "followup", "source": "memory",
                    "source_ref": str(cue.get("source_ref") or ""), "topic": str(cue.get("summary") or "")[:80],
                    "draft_text": str(cue.get("summary") or "")[:300], "audience_scope": f"group:{g['group_id']}",
                    "target_umos": [g["umo"]], "heat": 0.65,
                    "dedupe_key": f"cue:{cue.get('cue_id')}:{int(float(cue.get('due_at') or 0.0))}",
                    "ttl_seconds": ttl,
                }
                if mode == "shadow":
                    samples.append({**seed, "intent_id": f"preview_{cue['cue_id']}", "status": "pending"})
                elif self.mode() == "live":
                    await self._call("POST", WORLD_INTENTS_PATH, body=seed)
        return samples

    # ---- outcome handling -----------------------------------------------

    async def _adjust_state(self, persona_id: str, deltas: dict[str, float], now: float) -> None:
        if not persona_id:
            return
        await self._call("POST", WORLD_STATE_PATH, body={"persona_id": persona_id, "action": "adjust", "deltas": deltas})

    def _last_activity(self, umo: str) -> float:
        row = self.store.get_session(umo) or {}
        last = float(row.get("last_activity") or 0.0)
        sess = self.scheduler._sessions.get(umo)
        if sess is not None:
            last = max(last, float(getattr(sess, "last_activity", 0.0) or 0.0))
        return last

    async def _resolve_due_outcomes(self, now: float) -> None:
        await autonomy_feedback.resolve_due(self, now)

    # ---- prompt context -------------------------------------------------

    def _recent_lines(self, umo: str, limit: int = 6) -> list[str]:
        sess = self.scheduler._sessions.get(umo)
        if sess is None:
            return []
        try:
            nodes = sess.dag.get_recent_nodes(limit)
        except Exception:
            return []
        out: list[str] = []
        for n in nodes[-limit:]:
            text = str(getattr(n, "text", "") or "").strip().replace("\n", " ")[:160]
            if not text:
                continue
            name = str(getattr(n, "sender_name", "") or "群友")[:24]
            out.append(f"[{'我' if getattr(n, 'is_bot', False) else name}] {text}")
        return out

    async def _call_llm(self, *, prompt: str, system: str, provider_id: str, umo: str, timeout: float, choice: dict | None = None) -> str:
        sampling = {d.AUTONOMY_DECISION_PROMPT: "autonomy_choice", WANT: "growth_want", HOW: "growth_how",
                    REVIEW: "growth_review", autonomy_life.WRITE: "life_story"}
        options = {"group_sampling": sampling[system]} if system in sampling else {}
        if choice and system in {d.AUTONOMY_DECISION_PROMPT, WANT, HOW, autonomy_life.WRITE}:
            options["autonomy_schema"] = choice
        return str(await self.scheduler.hub.llm.chat(
            prompt, system=system, provider_id=provider_id, timeout=timeout, umo=umo, call_type="autonomy", **options,
        ) or "")

    def kick(self, *, default_persona_id: str = "") -> None:
        """Do not block the shared idle heartbeat while waiting for a background slot."""
        if self._worker is not None and not self._worker.done():
            return

        async def run() -> None:
            try:
                await growth_health.startup(self)
                await self.step(default_persona_id=default_persona_id)
            except Exception:
                logger.exception("Autonomy heartbeat failed")

        self._worker = asyncio.create_task(run(), name="chat-dynamics-autonomy")

    async def close(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    def _retry_after_busy(self, pid: str, now: float) -> None:
        count = self.store.fetchone(
            "SELECT COUNT(*) n FROM autonomy_cycles WHERE persona_id=? AND created_at>=? "
            "AND reason IN ('budget_busy','foreground_preempted')", (pid, now - 900),
        )
        if int((count or {}).get("n") or 0) > 2:
            self._schedule_next(pid, now, ran=True)
        else:
            self.repo.set_runtime(pid, next_due_at=now + random.uniform(60, 120), last_cycle_at=now, now=now)

    async def step(self, *, default_persona_id: str = "", now: float | None = None, force: bool = False,
                   only_persona: str = "") -> dict[str, Any]:
        """Run due persona-level autonomy cycles. Called from the existing 60s Core heartbeat."""
        ts = time.time() if now is None else float(now)
        await self._resolve_due_outcomes(ts)
        if self.mode() == "off":
            if not only_persona:
                self._postscripts.clear()
            return {"ran": [], "mode": "off"}
        idle = getattr(getattr(self.scheduler, "budget", None), "foreground_idle_remaining", None)
        if not force and callable(idle) and idle() > 0:
            return {"ran": [], "mode": self.mode(), "deferred": "foreground_busy"}
        postscripts: list[dict] = []
        await postscript.run_due(self, ts, only_persona=only_persona, results=postscripts)
        personas = self._collect_personas(default_persona_id, only_persona)
        ran: list[str] = []
        for pid in personas:
            lock = self._locks.setdefault(pid, asyncio.Lock())
            if lock.locked():
                continue
            async with lock:
                rt = self.repo.runtime(pid)
                if not force and ts < float(rt.get("next_due_at") or 0.0):
                    continue
                try:
                    await self._run_cycle(pid, ts, trigger=("manual" if force else "scheduled"))
                except Exception as exc:
                    logger.warning("Autonomy cycle failed for %s: %s", pid, type(exc).__name__, exc_info=True)
                    self.store.execute(
                        "UPDATE autonomy_cycles SET action='stay', reason='cycle_error', finished_at=? "
                        "WHERE persona_id=? AND started_at=? AND finished_at=0", (time.time(), pid, ts),
                    )
                    self._schedule_next(pid, ts, ran=False)
                ran.append(pid)
        self._maybe_prune(ts)
        return {"ran": ran, "mode": self.mode(), "postscripts": postscripts}

    def _collect_personas(self, default_persona_id: str, only_persona: str = "") -> list[str]:
        if only_persona:
            return [only_persona]
        # Never create a second default-persona cycle for the host fallback, or
        # let a private-only persona discover a group through an unbound row.
        bindings = {row["umo"]: (row.get("group_id"), row.get("persona_id"))
                    for row in self.store.list_sessions(limit=300).get("items", []) if row.get("umo")}
        for umo, sess in self.scheduler._sessions.items():
            prev = bindings.get(umo, ("", ""))
            gid = "" if getattr(sess, "is_private", False) else getattr(sess, "group_id", "")
            bindings[umo] = (gid, getattr(sess, "persona_id", "") or prev[1])
        seen = []
        allowed = self.tuning.get("autonomy_groups") or []
        for umo, (gid, persona) in bindings.items():
            if not gid or (allowed and not scope.matches(allowed, gid, umo)) or not scope.can_participate(self.scheduler, gid, umo):
                continue
            pid = str(persona or "default").strip() or "default"
            if pid not in seen:
                seen.append(pid)
        return seen[:8]

    def _maybe_prune(self, now: float) -> None:
        if now - self._last_prune < 3600.0:
            return
        self._last_prune = now
        try:
            self.repo.prune_cycles(retention_days=int(self.tuning.get("autonomy_journal_retention_days", 30)), now=now)
        except Exception:
            pass

    async def _run_cycle(self, persona_id: str, now: float, *, trigger: str) -> None:
        cycle_id = f"cyc_{uuid.uuid4().hex[:16]}"
        started_mono = time.monotonic()
        mode = self.mode()
        tuning = self.tuning
        ws = await self._get_world_state(persona_id)
        if not ws or str(ws.get("persona_id") or persona_id) != persona_id:
            self.repo.insert_cycle(cycle_id=cycle_id, persona_id=persona_id, started_at=now, mode=mode, trigger=trigger)
            self.repo.finish_cycle(cycle_id, action="stay", reason="world_unavailable", finished_at=time.time())
            self._schedule_next(persona_id, now)
            return
        state = dict(ws.get("autonomy") or {})
        clock = dict(ws.get("clock") or {})
        groups = candidate_groups(self.scheduler, self.repo, persona_id, tuning=tuning, now=now, clock=clock)
        sleeping = str(clock.get("state") or "").lower() == "sleep"
        quiet = sleeping or (bool(tuning.get("autonomy_quiet_hours_follow_world", True)) and bool(clock.get("quiet_now")))
        busy = str(clock.get("state") or "").lower() == "busy"
        active = not quiet and not busy and persona_id in self._collect_personas("")
        life = await autonomy_life.load(self, persona_id) if active else {}
        if life.get("persona_id"):
            ws["life_hint"] = autonomy_life.prompt(life, shared=autonomy_life.sharing(self))
        if active and await GrowthCycle(self, persona_id, mode, cycle_id, now, ws, groups).run():
            return
        intents: list[dict[str, Any]] = []
        if groups:
            if mode == self.mode() == "live":
                await autonomy_interest.migrate_group_interests(self, persona_id, groups, now=now)
                await autonomy_receipts.recover_due(self, persona_id)
            samples = await self._sync_memory_cues(persona_id, groups, now, mode=mode)
            intents = await self._list_intents(persona_id)
            refs = {it.get("source_ref") for it in intents}
            intents.extend(it for it in samples if it.get("source_ref") not in refs)
        eligible = self._eligible_intents(intents, groups, now)
        eligible = [it for it in eligible if await growth_context.valid_offer(
            self, persona_id, str(it.get("target_umo") or ""), it)]
        if any(it.get("source") == "memory" for it in eligible):
            valid = []
            for item in eligible:
                if item.get("source") != "memory" or await check_cue(
                    self, persona_id, str(item.get("target_umo") or (item.get("target_umos") or [""])[0]), item,
                ):
                    valid.append(item)
            eligible = valid
        actions, project_ids = await autonomy_actions.available(self, persona_id, now, ws, life) if active else ([], set())
        interests = await self._list_interests(persona_id) if active else []
        history = self.store.fetchall(
            "SELECT action,decision_json FROM autonomy_cycles WHERE persona_id=? AND mode=? AND created_at>=? "
            "AND finished_at>0 ORDER BY created_at DESC LIMIT 4", (persona_id, mode, now - 10800),
        )
        recent = [r["action"] for r in history]
        tried = {self.store.loads_json(r["decision_json"], {}).get("thread_id")
                 for r in history if r["action"] == "pursue"}
        state["reading_block"] = str(ws.get("reading_block") or "")
        state["eligible_groups"] = len(groups)
        if self.tuning.get("autonomy_life_enabled"):
            state["life"] = autonomy_life.overview(life)
        state["available_actions"] = [a["name"] for a in actions]
        state.update(action_budget=autonomy_actions.action_window(self, persona_id, now), recent_actions=recent)
        summary = [
            {"intent_id": it.get("intent_id"), "kind": it.get("kind"), "source": it.get("source"),
             "heat": it.get("heat"), "topic": str(it.get("topic") or "")[:120]}
            for it in eligible[:20]
        ]
        self.repo.insert_cycle(
            cycle_id=cycle_id, persona_id=persona_id, started_at=now, mode=mode, trigger=trigger,
            state=state, candidates=summary,
        )
        llm_calls = 0
        tokens_in = 0
        tokens_out = 0

        def finish(**kw: Any) -> None:
            kw.setdefault("finished_at", time.time())
            kw.setdefault("llm_calls", llm_calls)
            kw.setdefault("tokens_in", tokens_in)
            kw.setdefault("tokens_out", tokens_out)
            kw.setdefault("latency_ms", round((time.monotonic() - started_mono) * 1000.0, 1))
            self.repo.finish_cycle(cycle_id, **kw)

        if not active or (not groups and not actions):
            finish(action="stay", reason="quiet_hours" if quiet else ("busy" if busy else "no_eligible_group"))
            self._schedule_next(persona_id, now, ran=True)
            return

        drive = max(float(state.get("boredom") or 0.0), float(state.get("social_drive") or 0.0))
        if interests and (actions or groups):
            # A live Horizons interest is a legitimate source of curiosity drive.
            top_heat = float(interests[0].get("decayed_heat") or 0.0)
            drive = max(drive, float(state.get("curiosity") or 0.0) + min(30.0, 15.0 * top_heat))
        if not eligible and not actions and max(float(state.get(k) or 0) for k in ("boredom", "social_drive")) < 25:
            drive = 0.0
        if any(x.get("urgent") for x in life.get("choices", [])):
            drive = max(drive, float(d.DEFAULT_AUTONOMY_DRIVE_THRESHOLD))
        if not eligible and drive < float(d.DEFAULT_AUTONOMY_DRIVE_THRESHOLD):
            finish(action="stay", reason="below_threshold")
            self._schedule_next(persona_id, now, ran=True)
            return

        can_read = any(a["name"] == "read_horizons" for a in actions)
        threads = await self._list_threads(persona_id) if can_read else []
        threads = [t for t in threads if t.get("thread_id") and t["thread_id"] not in tried][:6]
        prompt = build_decision_prompt(
            state=state, clock=clock, groups=groups, intents=eligible,
            threads=threads, actions=actions, interests=interests, character=ws.get("character"), recent=recent,
            life_hint=ws.get("life_hint", ""), results=growth_context.prior_results(self.store, persona_id, mode, now),
        )
        allowed_groups = {choice_id(g, groups): str(g["umo"]) for g in groups}
        intent_by_id = {str(it["intent_id"]): it for it in eligible}
        thread_by_id = {str(th["thread_id"]): th for th in threads}
        action_names = {str(a.get("name") or "") for a in actions}
        llm_calls += 1
        tokens_in += estimate_tokens(d.AUTONOMY_DECISION_PROMPT + prompt)
        try:
            raw = await self._call_llm(
                prompt=prompt, system=d.AUTONOMY_DECISION_PROMPT, provider_id=self._provider_id(speak=False),
                choice=choice_format(groups, eligible, threads, actions, project_ids),
                umo=str(groups[0]["umo"]) if groups else "", timeout=d.DEFAULT_AUTONOMY_LLM_TIMEOUT,
            )
            tokens_out += estimate_tokens(raw)
        except BudgetBusyError as exc:
            preempted = isinstance(exc, BackgroundPreemptedError)
            finish(action="stay", reason="foreground_preempted" if preempted else "budget_busy",
                   llm_calls=int(preempted), tokens_in=tokens_in if preempted else 0)
            self._retry_after_busy(persona_id, now + time.monotonic() - started_mono)
            return
        except Exception as exc:
            logger.info("Autonomy decision call failed for %s: %s", persona_id, type(exc).__name__)
            finish(action="stay", reason="provider_error")
            self._schedule_next(persona_id, now, ran=True)
            return
        decision = parse_decision(
            raw, allowed_group_ids=allowed_groups, intent_ids=set(intent_by_id),
            allow_low_info=bool(tuning.get("autonomy_allow_low_info", True)),
            thread_ids=set(thread_by_id), action_names=action_names, project_ids=project_ids,
        )
        if decision is None:
            finish(action="stay", reason="invalid_decision", decision_json={"raw": str(raw)[:500],
                   "offered_threads": list(thread_by_id), "offered_actions": sorted(action_names)})
            self._schedule_next(persona_id, now, ran=True)
            return

        if self.mode() != mode or mode == "off":
            finish(action="stay", reason="mode_changed")
            self._schedule_next(persona_id, now, ran=True)
            return
        action = decision["action"]
        if action in {"pursue", "act", "defer", "drop"} and time.monotonic() - started_mono > 15:
            fresh = await self._get_world_state(persona_id)
            latest = (fresh or {}).get("clock") or {}
            if (not fresh or self.mode() != mode or latest.get("state") in {"sleep", "busy"}
                    or (latest.get("quiet_now") and self.tuning.get("autonomy_quiet_hours_follow_world", True))):
                finish(action="stay", reason="context_changed")
                self._schedule_next(persona_id, now, ran=True)
                return
        if mode == "shadow" and action in {"drop", "defer", "rest"}:
            finish(action=action, reason="shadow_candidate", intent_id=decision["intent_id"],
                   umo=allowed_groups.get(decision["group_id"], ""), decision_json={**decision, "shadow": True})
            self._schedule_next(persona_id, now, ran=True)
            return
        if action == "stay":
            finish(action="stay", reason=decision.get("reason") or "decided_stay", decision_json=decision)
            self._schedule_next(persona_id, now, ran=True)
            return
        if action == "rest":
            await self._adjust_state(persona_id, {"social_drive": -10.0}, now)
            finish(action="rest", reason=decision.get("reason") or "rest", decision_json=decision)
            self._schedule_next(persona_id, now, ran=True)
            return

        if action == "pursue":
            thread = thread_by_id.get(decision.get("thread_id") or "")
            if thread is None:
                finish(action="stay", reason="invalid_thread", decision_json=decision)
                self._schedule_next(persona_id, now, ran=True)
                return
            note = decision.get("reason") or "想继续了解一下"
            if mode == "shadow":
                finish(action="pursue", reason="shadow_candidate", decision_json={**decision, "shadow": True})
                self._schedule_next(persona_id, now, ran=True)
                return
            result = await autonomy_actions.pursue(self, persona_id, thread, now=now)
            if result.get("ok"):
                await self._adjust_state(persona_id, {"curiosity": -4.0, "boredom": -4.0}, now)
            finish(action="pursue" if result.get("ok") else "stay",
                   reason=note if result.get("ok") else "pursue_skipped:" + str(result.get("reason") or "unavailable"),
                   decision_json={**decision, "thread_title": str(thread.get("title") or ""), "action_result": result})
            self._schedule_next(persona_id, now, ran=True)
            return

        if action == "act":
            if decision["action_name"] in autonomy_life.NAMES:
                result = await autonomy_life.perform(self, persona_id, mode, cycle_id, life, ws, decision)
                llm_calls += result.pop("llm_calls")
                tokens_in += result.pop("tokens_in")
                tokens_out += result.pop("tokens_out")
                finish(**result)
                if result["reason"] in {"budget_busy", "foreground_preempted"}:
                    self._retry_after_busy(persona_id, now + time.monotonic() - started_mono)
                    return
            elif mode == "shadow":
                finish(action="act", reason="shadow_candidate", decision_json={**decision, "shadow": True})
            else:
                finish(**(await autonomy_actions.run_selected(self, persona_id, now, decision)))
            self._schedule_next(persona_id, now, ran=True)
            return

        target = intent_by_id.get(decision["intent_id"])
        gid = decision["group_id"] or (group_for_intent(target, groups) if target else "")
        group = select_group(groups, gid)
        if group is None or (target and not intent_allows_group(target, umo=group["umo"], group_id=group["group_id"])):
            finish(action="stay", reason="scope_mismatch", decision_json=decision)
        elif action == "observe":
            lines = self._recent_lines(group["umo"])
            if mode == "live" and lines:
                await self._adjust_state(persona_id, {"boredom": -2.0}, now)
            finish(action="observe", umo=group["umo"], decision_json={**decision, "observed_lines": len(lines)},
                   reason=decision.get("reason") or "observe")
        elif action in {"drop", "defer"}:
            await self._change_intent(persona_id, group, decision, target, now, finish)
        elif action == "speak":
            result = await draft_and_send(
                self, pid=persona_id, mode=mode, group=group, ws=ws, cycle_id=cycle_id, now=now,
                started_mono=started_mono, decision=decision, target=target, trigger=trigger,
            )
            llm_calls += result.pop("llm_calls")
            tokens_in += result.pop("tokens_in")
            tokens_out += result.pop("tokens_out")
            finish(**result)
            if result.get("reason") in {"budget_busy", "foreground_preempted"}:
                self._retry_after_busy(persona_id, now + time.monotonic() - started_mono)
                return
        self._schedule_next(persona_id, now, ran=True)

    async def _change_intent(self, pid: str, group: dict[str, Any], decision: dict[str, Any],
                             target: dict[str, Any] | None, now: float, finish: Any) -> None:
        action = decision["action"]
        minutes = decision["defer_minutes"]
        if target is None and action == "defer":
            seed = new_intent(pid, group, decision["new_thought"], now=now, defer_minutes=minutes)
            res = await self._call("POST", WORLD_INTENTS_PATH, body={"action": "create", **seed})
            target = ((res or {}).get("data") or {}).get("intent")
        if not target or not target.get("intent_id") or self.mode() != "live":
            finish(action="stay", reason=action + "_failed", decision_json=decision)
            return
        until = now + minutes * 60
        if action == "defer" and target.get("expires_at") and float(target["expires_at"]) <= until:
            # A deferral cannot grant new lifetime to a cue that will already be stale.
            until = max(now + 60, float(target["expires_at"]) - 60)
        res = await self._call("POST", WORLD_INTENTS_PATH, body={
            "persona_id": pid, "intent_id": target["intent_id"], "action": action, "until": until,
            "reason": decision.get("reason") or action,
        })
        ok = bool((res or {}).get("ok") and ((res or {}).get("data") or {}).get("intent"))
        finish(action=action if ok else "stay", intent_id=target["intent_id"], umo=group["umo"],
               reason=(decision.get("reason") or action) if ok else action + "_failed", decision_json=decision)
