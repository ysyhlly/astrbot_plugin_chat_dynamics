"""One bounded, independently receipted exploration per due persona. This module cannot send platform messages."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from .. import defaults as d
from ..sdk import estimate_tokens
from ..sdk.agency import growth_flags
from ..sdk.growth import SCHEDULER_RECEIPT, plain
from . import agency_attention, agency_formats, growth_review
from . import autonomy_actions as actions
from . import growth_context as gc
from . import growth_planning as plan
from .agency_context import materials
from .autonomy_gate import candidate_groups
from .budget import BackgroundPreemptedError, BudgetBusyError

log = logging.getLogger("chat_dynamics.growth")


def _next_scope(service: Any, pid: str, mode: str, now: float, rooms: dict) -> str | None:
    if not rooms or actions.growth_budget_left(service, pid, now) <= 0:
        return None
    t = service.tuning
    rows = service.store.fetchall(
        "SELECT umo,MAX(created_at) AS last FROM autonomy_cycles WHERE persona_id=? AND trigger='growth' AND mode=? "
        "AND reason NOT IN ('budget_busy','foreground_preempted') GROUP BY umo", (pid, mode),
    )
    previous = {r["umo"]: r["last"] for r in rows}
    # When a room had no visible material we considered a personal goal instead. Rotate
    # past that empty room as well, so it cannot starve a less recent conversation.
    skipped = service.store.fetchall(
        "SELECT json_extract(state_json,'$.sampled_umo') AS scope,MAX(created_at) AS last FROM autonomy_cycles "
        "WHERE persona_id=? AND trigger='growth' AND mode=? AND json_valid(state_json) "
        "AND reason NOT IN ('budget_busy','foreground_preempted') AND created_at>? GROUP BY scope",
        (pid, mode, now - 30 * 86400),
    )
    for r in skipped:
        if r["scope"]:
            previous[r["scope"]] = max(previous.get(r["scope"], 0), r["last"])
    if previous and max(previous.values()) > now - 3600 * max(1, int(t.get("autonomy_growth_interval_hours", 4))):
        return None
    if not previous:
        return max(rooms, key=service._last_activity)
    # A personal turn does not need a sendable room. Give independent interests time alongside social ones.
    personal = previous.get("", 0)
    last_group = max((previous.get(u, 0) for u in rooms), default=0)
    if personal < last_group and (not personal or now - personal >= 12 * 3600):
        return ""
    return min(rooms, key=lambda u: (previous.get(u, 0), -service._last_activity(u)))


class GrowthCycle:
    def __init__(self, service: Any, pid: str, mode: str, cycle_id: str, now: float, ws: dict, groups: list) -> None:
        self.svc, self.pid, self.mode = service, pid, mode
        self.cid, self.now, self.ws, self.groups = cycle_id, now, ws, groups
        self.started = time.monotonic()
        self.usage = {"llm_calls": 0, "tokens_in": 0, "tokens_out": 0}
        self.umo = ""
        self.ctx: dict = {}
        self.attempted = False
        self.choice: dict = {}
        self.advanced = growth_flags(service.tuning)
        self.limit = max(1, min(3, int(service.tuning.get("autonomy_agency_steps", 2)))) if self.advanced else 1
        self.index = 1
        self.parent = ""
        self.receipt: dict = {}

    def finish(self, reason: str, *, action: str = "stay", receipt: dict | None = None) -> None:
        report = {k: v for k, v in self.choice.items() if k in
                  ("operation", "thread_id", "method_id", "after_hours", "revision")}
        if self.parent:
            report.update(parent=self.parent, step=self.index)
        if self.choice.get("audience"):
            report["audience"] = self.choice["audience"]
        if self.ctx.get("review_key"):
            report["review_key"] = self.ctx["review_key"]
        if self.mode == "shadow":
            report["shadow"] = True
            # A preview is never read as a completed event by the planner.
            report["preview"] = {k: self.choice[k] for k in ("title", "motive", "next_step", "work_title", "text", "method_title", "guidance")
                                 if self.choice.get(k) and not self.choice.get("private_only")}
        if receipt:
            self.receipt = receipt
            report["action_result"] = {k: receipt[k] for k in ("thread_id", "event_id", "revision", "work_revision",
                                                                 "operation", "review_id") if k in receipt}
        if self.attempted and not receipt:
            report["failure"] = reason
            reason = "action_incomplete"
        self.svc.repo.finish_cycle(
            self.cid, action=action, reason=reason[:100], umo=self.umo, decision_json=report,
            finished_at=time.time(), latency_ms=round((time.monotonic() - self.started) * 1000, 1), **self.usage,
        )
        if reason in {"budget_busy", "foreground_preempted"}:
            self.svc._retry_after_busy(self.pid, self.now + time.monotonic() - self.started)
        else:
            self.svc._schedule_next(self.pid, self.now, ran=True)

    def guard(self) -> None:
        s = self.svc
        rooms = gc.rooms(s, self.pid)
        if (s.mode() != self.mode or not gc.enabled(s, preview=True) or not rooms or growth_flags(s.tuning) != self.advanced
                or self.umo and self.umo not in rooms or actions.growth_budget_left(s, self.pid, self.now) <= 0):
            raise ValueError("growth_context_changed")

    async def recheck(self) -> None:
        self.guard()
        fresh = await self.svc._get_world_state(self.pid)
        clock = (fresh or {}).get("clock") or {}
        if (not fresh or fresh.get("persona_id") != self.pid or clock.get("state") in {"sleep", "busy"}
                or clock.get("quiet_now") and self.svc.tuning.get("autonomy_quiet_hours_follow_world", True)):
            raise ValueError("growth_context_changed")
        refs = self.ctx["refs"]
        if set(refs) != await gc.valid_refs(self.svc, self.pid, self.umo, refs):
            raise ValueError("source_unavailable")
        if self.advanced and self.index > int(self.svc.tuning.get("autonomy_agency_steps", 2)):
            raise ValueError("step_limit_changed")
        if self.choice.get("method_id") or self.ctx.get("facets") or self.ctx.get("feedback_keys"):
            frame = await gc.frame(self.svc, self.pid, self.umo)
            method = self.choice.get("method_id")
            if method and method not in {p["practice_id"] for p in frame.get("practices", [])}:
                raise ValueError("method_changed")
            fresh_facets = {(f["facet_id"], f["revision"]) for f in frame.get("facets", [])}
            if any((f["facet_id"], f["revision"]) not in fresh_facets for f in self.ctx.get("facets", {}).values()):
                raise ValueError("facet_changed")
            current_feedback = {(r["thread_id"],r["ref"],r["version"]) for r in frame.get("feedback", [])}
            if not set(self.ctx.get("feedback_keys", [])) <= current_feedback:
                raise ValueError("source_unavailable")
        if self.ctx.get("selected"):
            row = await self.svc._call("GET", gc.GOALS, params={
                "persona_id": self.pid, "umo": self.umo, "thread_id": self.choice["thread_id"], "view": "goal"})
            current = (row or {}).get("goal") or {}
            if current.get("revision") != self.choice["revision"] or current.get("status") != self.ctx["selected"]["status"]:
                raise ValueError("stale_goal")
        self.guard()

    async def ask(self, system: str, prompt: str, *, shape: dict | None = None) -> str:
        self.guard()
        if self.advanced and system in {plan.WANT, plan.HOW}:
            if shape is None:
                shape = agency_formats.want(self.ctx) if system == plan.WANT else agency_formats.how(self.ctx)
            prompt += ("\n仅填写所选分支的必要字段，动机和计划各一句，短稿控制在160字内。"
                       "用二到六字的主题词作 cues。精简，勿复述示例，不能编造读过、做过的事情。")
        self.usage["llm_calls"] += 1
        estimate = estimate_tokens(system + prompt)
        self.usage["tokens_in"] += estimate
        try:
            answer = await self.svc._call_llm(prompt=prompt, system=system,
                                              provider_id=self.svc._provider_id(speak=system in {plan.HOW, growth_review.REVIEW}),
                                              umo=self.umo, timeout=d.DEFAULT_AUTONOMY_LLM_TIMEOUT,
                                              **({"choice": shape} if shape else {}))
        except BackgroundPreemptedError:
            raise
        except BudgetBusyError:
            self.usage["llm_calls"] -= 1
            self.usage["tokens_in"] -= estimate
            raise
        except Exception as exc:
            raise ValueError("growth_provider_error") from exc
        self.usage["tokens_out"] += estimate_tokens(answer)
        return answer

    async def choose_action(self) -> None:
        s, pid, ctx = self.svc, self.pid, self.ctx
        g = ctx["selected"]
        allow = {a["name"] for a in actions.action_catalog(s, pid, self.now)}
        games = await actions.wiki_games(s) if not self.umo and "wiki_search" in allow else []
        project = None
        if g["project_id"] and not self.umo:
            listed = await s._call("GET", actions.WORLD_PROJECTS_PATH, params={"persona_id": pid})
            projects = ((listed or {}).get("data") or {}).get("items", [])
            project = next((p for p in projects if p.get("persona_id") == pid and p["project_id"] == g["project_id"]), None)
        eligible = [r for r in self.groups if not self.umo or r["umo"] == self.umo]
        targets = [r["umo"] for r in eligible]
        if self.advanced:
            ctx["targets"] = {f"a{i}": r["umo"] for i, r in enumerate(eligible, 1)}
            ctx["audiences"] = {f"a{i}": {"安静分钟": int(r.get("idle_minutes", 0)),
                                         "常活跃小时": r.get("autonomy_profile", {}).get("active_hours", []),
                                         "今天已分享": r.get("sent_today", 0)} for i, r in enumerate(eligible, 1)}
            ctx["steps_left"] = min(self.limit-self.index+1, actions.growth_budget_left(s, pid, self.now))
        prompt = plan.capabilities(ctx, can_offer=bool(targets), allow=allow,
                                   games=[plain(x["name"], 30) for x in games], project=project)
        await self.recheck()
        self.choice = plan.action(await self.ask(plan.HOW, prompt), ctx, self.choice)
        if self.choice["operation"] == "offer" and not self.advanced:
            self.choice.update(target_umo=targets[0], proactive=True)

    async def _side_effect(self, payload: dict) -> dict:
        op = payload["operation"]
        result = {}
        if op == "browse":
            if not self.advanced or not self.umo:
                raise ValueError("scoped_action_forbidden")
            response = await materials(self.svc, self.pid, self.umo, "lookup", search=payload["query"])
            hits = response.get("items", [])
            if not hits:
                raise ValueError("no_visible_match")
            refs = set(self.ctx["refs"]) | {x["ref"] for x in hits}
            if len(refs) > 48:
                raise ValueError("too_many_sources")
            self.ctx["refs"] = payload["refs"] = sorted(refs)
            payload["result"] = "本群曾有人提到，未核实：" + " / ".join(x["text"][:90] for x in hits)
            await self.recheck()
        if op in {"opinion", "reflect"}:
            self.attempted = True
            result = await self.svc._call("POST", gc.OPINIONS, body=payload, receipt=SCHEDULER_RECEIPT) or {}
            if not result.get("ok"):
                raise ValueError(result.get("reason") or "growth_memory_unavailable")
            payload["result"] = ("已提请审阅观点，尚未生效" if op == "opinion" else "我当时的感想：" + payload["text"])
        elif op in {"wiki_search", "take_snapshot", "plan_tomorrow"}:
            if self.umo:
                raise ValueError("scoped_action_forbidden")
            self.attempted = True
            result = await actions.execute_action(self.svc, op, self.pid, now=self.now,
                                                  query=payload.get("query") or payload.get("text", ""))
            if not result.get("ok"):
                raise ValueError(result.get("reason") or "tool_failed")
            if op == "wiki_search":
                matches = [r["title"] + " " + r["snippet"] for r in result.get("excerpts", []) if r["title"]]
                if not matches:
                    raise ValueError("no_usable_wiki_results")
                payload["result"] = "百科检索摘要，未阅读全文：" + " / ".join(matches[:2])
            elif op == "take_snapshot":
                if not result.get("postcard_id"):
                    raise ValueError("missing_postcard")
                payload["result"] = "保留了一张随手拍 " + result["postcard_id"]
            else:
                payload["result"] = "已安排，仍未完成：" + payload["text"][:80]
        return result

    async def perform(self) -> None:
        await self.recheck()
        data = {**self.choice, "action": "commit", "event_id": self.cid, "persona_id": self.pid,
                "umo": self.umo, "refs": self.ctx["refs"]}
        if data.get("private_only"):
            if self.umo or not self.advanced:
                raise ValueError("private_scope_required")
            data["action"] = "diary"
        if data["operation"] == "offer":
            targets = candidate_groups(self.svc.scheduler, self.svc.repo, self.pid, tuning=self.svc.tuning,
                                       now=self.now, clock=self.ws["clock"])
            if data["target_umo"] not in {t["umo"] for t in targets}:
                raise ValueError("target_changed")
        if self.mode == "shadow":
            self.finish("shadow_candidate", action="grow")
            return
        extra = await self._side_effect(data)
        if self.attempted:
            await self.recheck()
        self.guard()
        receipt = await self.svc._call("POST", gc.GOALS, body=data, receipt=SCHEDULER_RECEIPT)
        if not receipt or not receipt.get("ok"):
            raise ValueError((receipt or {}).get("reason") or "world_write_unavailable")
        if extra.get("review_id"):
            receipt["review_id"] = extra["review_id"]
        self.finish("grow:" + data["operation"], action="grow", receipt=receipt)
        try:
            self.svc.store.record_audit(actor="autonomy", domain="autonomy", action="grow:" + data["operation"],
                                        detail={"cycle_id": self.cid, "thread_id": receipt.get("thread_id", "")}, created_at=self.now)
        except Exception:
            log.warning("Growth audit unavailable for committed event %s", self.cid)

    async def diary(self) -> None:
        # This context has only private actions. There is no path from these notes to a public draft.
        if self.umo or not self.advanced:
            raise ValueError("private_scope_required")
        entries = {f"d{i}": r for i, r in enumerate(self.ctx["private_notes"], 1)}
        refs = sorted({ref for row in entries.values() for ref in row["refs"]})
        if len(refs) > 48:
            raise ValueError("too_many_sources")
        self.ctx["refs"] = refs
        await self.recheck()
        pages = {k: [r["topic"], r["content"]] for k, r in entries.items()}
        prompt = ("这是独处的私人随记。只能选 leave 保留原样、discard 丢掉一页、reconsider 改写一页。"
                  "后两者填 facet_id，改写另填 topic 和 text。不要分享，也不形成对别人的判断。\n"
                  + json.dumps(pages, ensure_ascii=False))
        obj = plan._parse(await self.ask(plan.HOW, prompt, shape=agency_formats.diary(pages)))
        op = obj.get("operation")
        if op == "leave":
            self.choice = {"operation": "leave"}
            return
        row = entries.get(str(obj.get("facet_id")))
        if not row or op not in ("discard", "reconsider"):
            raise ValueError("private_scope_required")
        self.choice = {"private_only": True, "operation": op, "facet_id": row["facet_id"],
                       "facet_revision": row["revision"], "topic": obj.get("topic"), "text": obj.get("text")}

    async def explore(self) -> None:
        current = self
        while (current.receipt and current.choice.get("again") and current.index < self.limit
               and self.mode == "live" and self.advanced and self.svc.mode() == self.mode
               and growth_flags(self.svc.tuning) and gc.enabled(self.svc)
               and actions.growth_budget_left(self.svc, self.pid, self.now) > 0):
            tid = current.receipt["thread_id"]
            child = GrowthCycle(self.svc, self.pid, self.mode, "cyc_"+uuid.uuid4().hex[:16], self.now, self.ws, [])
            child.umo, child.parent, child.index = self.umo, self.cid, current.index+1
            child.limit = min(child.limit, self.limit)
            if child.index > child.limit:
                break
            self.svc.repo.insert_cycle(cycle_id=child.cid, persona_id=self.pid, started_at=self.now,
                                       trigger="growth", mode=self.mode, state={"parent": self.cid,
                                       "step": child.index, "wake": "continue", "sampled_umo": self.umo})
            try:
                child.guard()
                bundle = await gc.frame(self.svc, self.pid, self.umo)
                if not bundle:
                    raise ValueError("missing_frame")
                bundle.update(agency=True, focus=tid, wake="刚完成一步，仍可改变主意")
                ctx = child.ctx = plan.prepare(bundle, self.ws, self.now, lane=self.umo, lessons=[])
                selected = next((x for x in ctx["goals"].values() if x["thread_id"] == tid), None)
                if (not selected or selected["status"] != "active" or selected["revision"] != current.receipt["revision"]
                        or not any(e["event_id"] == current.cid for e in ctx["events"])):
                    raise ValueError("stale_goal")
                ctx.update(selected=selected, chain=[current.receipt["operation"], plain(current.receipt["result"], 160)])
                child.choice = {"thread_id": tid, "revision": selected["revision"]}
                await child.choose_action()
                if child.choice["operation"] == "leave":
                    child.finish("growth_leave")
                    break
                await child.perform()
            except BudgetBusyError as exc:
                child.finish("foreground_preempted" if isinstance(exc, BackgroundPreemptedError) else "budget_busy")
                break
            except ValueError as exc:
                child.finish(str(exc)[:90])
                break
            except Exception:
                log.exception("Follow-up exploration failed %s", child.cid)
                child.finish("growth_error")
                break
            current = child

    async def run(self) -> bool:
        s = self.svc
        if not gc.enabled(s, preview=True):
            return False
        bound = gc.rooms(s, self.pid)
        scope = _next_scope(s, self.pid, self.mode, self.now, bound)
        if scope is None:
            return False
        attention = await agency_attention.choose(s, self.pid, self.mode, self.now, bound, scope)
        scope = attention["scope"]
        self.umo = scope
        bundle = await gc.frame(s, self.pid, scope)
        if not bundle:
            return False
        if scope and not (bundle.get("messages") or bundle.get("feedback") or bundle["goals"] or bundle["stances"]):
            self.umo = ""
            bundle = await gc.frame(s, self.pid, "")
            if not bundle:
                return False
        lessons = gc.prior_results(s.store, self.pid, self.mode, self.now) if not self.umo else []
        if self.advanced:
            if scope == self.umo:
                bundle.update(agency=True, focus=attention["focus"], wake=attention["wake"], clues=attention["clues"])
            else:
                bundle["agency"] = True
        self.ctx = plan.prepare(bundle, self.ws, self.now, lane=self.umo, lessons=lessons)
        s.repo.insert_cycle(cycle_id=self.cid, persona_id=self.pid, started_at=self.now, mode=self.mode,
                            trigger="growth", state={"priority": attention["priority"], "wake": attention["wake"],
                                                     "focus": attention["focus"], "focus_revision": attention.get("revision"),
                                                     "sampled_umo": scope, "eligible_groups": len(self.groups), "source_count": len(self.ctx["sources"]),
                                                     "due_goals": len(self.ctx["goals"])})
        try:
            review = growth_review.candidate(s, self.ctx, self.now, self.mode)
            if review:
                target, prompt = review
                raw = await self.ask(growth_review.REVIEW, prompt)
                self.choice = growth_review.parse(raw, self.ctx, target)
            else:
                raw = await self.ask(plan.WANT, self.ctx["prompt"])
                self.choice = plan.desire(raw, self.ctx)
                if self.choice["operation"] == "daydream":
                    await self.diary()
                if self.choice["operation"] == "continue":
                    await self.choose_action()
            if self.choice["operation"] == "leave":
                self.finish("review_leave" if review else "growth_leave")
            else:
                await self.perform()
                if self.receipt and self.choice.get("again"):
                    try:
                        await self.explore()
                    except Exception:
                        log.exception("Unable to start another step after %s", self.cid)
        except BudgetBusyError as exc:
            self.finish("foreground_preempted" if isinstance(exc, BackgroundPreemptedError) else "budget_busy")
        except ValueError as exc:
            self.finish(str(exc)[:90])
        except Exception:
            log.exception("Growth step failed for cycle %s", self.cid)
            self.finish("growth_error")
        return True
