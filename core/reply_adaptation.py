"""Join approved member observations, existing evidence and decided reply rhythm.

This module never recalls memory, approves learning, changes admission or writes a
persona. It only references evidence that survived the existing material filters.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import time

from . import member_boundary
from .integrations import dynamics_horizons, dynamics_learning

GUIDANCE = ""
SCENE_GUIDANCE = "scene_patterns 为同群表达参考，仅在贴合当前语境时借鉴，不照搬台词。"

PROFILE_CATEGORIES = {"style", "typing_habit", "preference", "expression_example"}
SCOPE_KEYS = ("platform", "umo", "persona_id", "instance_id")
_GUARD_COALESCE_TTL_SECONDS = 0.25
_STREAM_GUARD_INTERVAL_SECONDS = 0.5


class _CoalescedCheck:
    """Coalesce back-to-back True checks within a tiny TTL; never cache False; supports force=True."""

    def __init__(self, fn, *, ttl: float = _GUARD_COALESCE_TTL_SECONDS, initial_ok: bool = False):
        self._fn = fn
        self._ttl = max(0.0, float(ttl))
        self._last_ok_mono = time.monotonic() if initial_ok else 0.0

    def __call__(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and self._last_ok_mono > 0.0 and (now - self._last_ok_mono) < self._ttl:
            return True
        ok = bool(self._fn())
        self._last_ok_mono = now if ok else 0.0
        return ok


def _invoke_guard(guard, *, force: bool = False) -> bool:
    if force:
        try:
            return bool(guard(force=True))
        except TypeError:
            pass
    return bool(guard())


def split_prompt(prompt):
    """Remove the structured learning and horizons envelopes before constructing model messages."""
    try:
        payload = json.loads(prompt)
    except (ValueError, TypeError):
        return prompt, {}, None
    if not isinstance(payload, dict):
        return prompt, {}, None
    packet = payload.pop("dynamics_learning_reply", None)
    horizons = payload.pop("_horizons_v1", None)
    if packet is not None or horizons is not None:
        payload.pop("reviewed_learning_context", None)
        prompt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if isinstance(horizons, dict) and horizons:
        payload = dict(payload, _horizons_v1=horizons)
    return prompt, payload, packet


def private_packet(host, owned_event, persona, previous=None):
    """Consume a scope resolved by this exact owned request's learning hook."""
    handoff = getattr(owned_event, "_dynamics_learning_private_scope_v1", None)
    source = dynamics_learning.provider(host) if host is not None else None
    if (
        not isinstance(handoff, dict)
        or handoff.get("owner") is not source
        or handoff.get("event") is not owned_event
        or source is None
    ):
        return previous
    scope = handoff.get("scope", {})
    umo = str(getattr(owned_event, "unified_msg_origin", ""))
    if not isinstance(scope, dict) or scope.get("umo") != umo or ":GroupMessage:" in umo:
        return previous
    old = previous if isinstance(previous, dict) else {}
    authorization = {
        "scope": umo,
        "persona": hashlib.sha256((str(persona.persona_id) + "\0" + str(persona.prompt)).encode()).hexdigest(),
        "member": str(owned_event.get_sender_id()),
        "baseline": old.get("baseline", ""),
        "host_version": old.get("host_version", dynamics_learning.HOST_VERSION),
    }
    selected = dynamics_learning.read(
        source, authorization, str(getattr(owned_event, "_cd_original_user_text_v1", "")), scope
    )
    projection = selected.get("reply_projection")
    return (
        {**projection, **authorization, "versions": selected["versions"]} if isinstance(projection, dict) else previous
    )


def _same_scope(left, right):
    return (
        isinstance(left, dict)
        and isinstance(right, dict)
        and all(left.get(k) == right.get(k) and right.get(k) for k in SCOPE_KEYS)
    )


def _words(text):
    return set(re.findall("[a-z0-9_]{2,}", text.lower())) | {
        text[i : i + 2] for i in range(len(text) - 1) if all("\u4e00" <= c <= "\u9fff" for c in text[i : i + 2])
    }


def _shared_context(material, managed, payload, speaker):
    result = {
        "memory_refs": [],
        "boundary_refs": [],
        "dialogue_ref": None,
    }
    conversation = payload.get("conversation", {})
    dialogue = conversation.get("dialogue", {}) if isinstance(conversation, dict) else {}
    if (
        isinstance(dialogue, dict)
        and dialogue.get("user_id") == speaker
        and dialogue.get("last_bot_message_id")
        and isinstance(dialogue.get("source_message_ids"), (list, tuple))
        and dialogue["last_bot_message_id"] in dialogue["source_message_ids"]
    ):
        result["dialogue_ref"] = {
            "path": "conversation.dialogue",
            "source_message_ids": list(dialogue["source_message_ids"])[:12],
        }
    view = managed.get("evidence_view", {}) if isinstance(managed, dict) else {}
    if not isinstance(view, dict) or view.get("available") is not True or view.get("schema_version") != 1:
        return result
    scope = managed.get("scope", {})
    if not all(scope.get(k) for k in SCOPE_KEYS):
        return result
    from .narrative import _narrative_scope_key

    expected = _narrative_scope_key({k: scope[k] for k in SCOPE_KEYS})
    if view.get("scope_key") != expected:
        return result
    canonical = {a.get("atom_id"): a for a in view.get("atoms", []) if isinstance(a, dict)}
    query = _words(str(conversation.get("text", "")))
    ranked = []
    seen = set()
    for slot, rows in material.get("evidence_slots", {}).items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            atom = canonical.get(row.get("atom_id"))
            if (
                not atom
                or atom.get("claim") != row.get("claim")
                or atom.get("scope", {}).get("scope_key") != expected
                or atom.get("status") in {"withdrawn", "superseded", "disputed", "invalid", "rejected"}
                or row.get("atom_id") in seen
            ):
                continue
            refs = atom.get("source_refs", [])
            authors = {str(r.get("author_id", r.get("actor_id", ""))) for r in refs if isinstance(r, dict)}
            subjects = {str(uid) for uid in atom.get("subject_ids", []) if isinstance(uid, (str, int))}
            if speaker not in authors or speaker not in subjects:
                continue
            # The canonical memory service must have resolved an actual event.
            if not any(isinstance(root, str) and root.startswith("ev1:") for root in atom.get("root_evidence_ids", [])):
                continue
            if (
                atom.get("valid_until") is not None
                and isinstance(atom["valid_until"], (int, float))
                and atom["valid_until"] <= time.time()
            ):
                continue
            seen.add(row["atom_id"])
            pointer = {
                "atom_id": row["atom_id"],
                "slot": slot,
                "kind": row.get("kind"),
                "status": row.get("status"),
            }
            if slot == "commitments_and_boundaries":
                result["boundary_refs"].append(pointer)
            else:
                overlap = len(query & _words(str(row.get("claim", ""))))
                stamp = atom.get("valid_from") if isinstance(atom.get("valid_from"), (int, float)) else 0
                ranked.append((overlap, stamp, pointer))
    result["memory_refs"] = [r[2] for r in sorted(ranked, key=lambda r: (r[0], r[1]), reverse=True)[:3]]
    plan = payload.get("response_plan", {})
    attention = payload.get("attention_plan", {})
    if (
        isinstance(plan, dict)
        and plan.get("action") in {"acknowledge", "close"}
        or isinstance(attention, dict)
        and attention.get("mode") == "light"
    ):
        result["memory_refs"] = []  # A light acknowledgement does not need a recap.
    result["boundary_refs"] = result["boundary_refs"][:4]
    return result


def _rhythm(payload, speaker):
    plan = payload.get("response_plan", {})
    constraints = payload.get("delivery_constraints", {})
    conversation = payload.get("conversation", {})
    dialogue = conversation.get("dialogue", {}) if isinstance(conversation, dict) else {}
    if not isinstance(dialogue, dict) or dialogue.get("user_id") != speaker:
        dialogue = {}

    def value(data, key):
        return str(data.get(key, ""))[:80] if isinstance(data, dict) else ""

    return {
        "action": value(plan, "action"),
        "length": value(plan, "length"),
        "rhythm_state": value(constraints, "rhythm_state"),
        "rhythm_action": value(constraints, "rhythm_action"),
        "continuation_kind": value(dialogue, "continuation_kind"),
        "next_step": value(dialogue, "next_step"),
        "pending_question": dialogue.get("question_pending") is True,
        "closed": dialogue.get("closed") is True,
        "user_updates": len(dialogue.get("user_updates", []))
        if isinstance(dialogue.get("user_updates"), (list, tuple))
        else 0,
        "fragment_count": len(conversation.get("messages", []))
        if isinstance(conversation.get("messages"), list)
        else 0,
    }


def projection_current(packet, latest, required=True):
    projection = latest.get("reply_projection")
    if not isinstance(projection, dict):
        return not required
    if any(packet.get(k) != projection.get(k) for k in ("scope", "persona", "member")):
        return False
    if isinstance(packet.get("character_scope"), dict) and not _same_scope(
        packet["character_scope"], projection.get("character_scope")
    ):
        return False

    def stable(row):
        return json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)

    current = {
        stable(r) for r in projection.get("items", []) if isinstance(r, dict) and r.get("category") != "social_snapshot"
    }
    return all(
        stable(r) in current
        for r in packet.get("items", [])
        if isinstance(r, dict) and r.get("category") != "social_snapshot"
    )


def filter_learning_items(host, event, items, scope, speaker, versions):
    """Shared production and admin-preview boundary filtering; no model or sends."""
    learned = []
    frames = []
    rows = {}
    for index, row in enumerate(items[:30]):
        if (
            not isinstance(row, dict)
            or row.get("member") not in ("", speaker)
            or not isinstance(row.get("source_id"), str)
        ):
            continue
        if row.get("category") != "social_snapshot" and row["source_id"] not in versions:
            continue
        token = "learning:" + str(index)
        rows[token] = row
        frame = {
            "_cd_boundary_token": token,
            "subject_id": row.get("member", ""),
            "source_uids": row.get("source_uids", []),
            "provenance_complete": row.get("provenance_complete") is True,
            "text": json.dumps(row, ensure_ascii=False),
        }
        if len(frame["source_uids"]) == 1:
            frame["author_uid"] = frame["source_uids"][0]
        frames.append(frame)

    def filtered():
        output, state = member_boundary.filter_material(
            host, event, {"context_items": frames}, purpose="reply", scope=scope
        )
        if not state.available and (member_boundary.fail_closed(state) or state.service is not None):
            raise member_boundary.BoundaryCancelled("reply_learning_filter_unavailable")
        return (
            {
                r.get("_cd_boundary_token"): r.get("text", "")
                for r in output.get("context_items", [])
                if isinstance(r, dict) and r.get("_cd_boundary_token") in rows
            }
            if isinstance(output, dict)
            else {}
        )

    kept = filtered()
    for token, text in kept.items():
        try:
            row = json.loads(text)
        except (ValueError, TypeError):
            continue
        if (
            isinstance(row, dict)
            and row.get("source_id") == rows[token]["source_id"]
            and row.get("member") == rows[token].get("member")
        ):
            learned.append(row)
    return learned, kept, filtered


def compose(material, managed, payload, packet, host, event, persona):
    """Build a single provider-facing layer, plus a cached pre-call validity guard."""
    managed = managed if isinstance(managed, dict) else {}
    horizons_proj = payload.get("_horizons_v1") if isinstance(payload, dict) else None
    if not (isinstance(horizons_proj, dict) and horizons_proj):
        horizons_proj = managed.get("horizons_reply_projection")
    horizons_source = (
        dynamics_horizons.provider(host)
        if (host is not None and isinstance(horizons_proj, dict) and horizons_proj)
        else None
    )
    conversation = payload.get("conversation", {}) if isinstance(payload, dict) else {}
    speaker = str(conversation.get("author", "")) if isinstance(conversation, dict) else ""
    scope = managed.get("scope", {})
    if not scope and isinstance(packet, dict) and isinstance(packet.get("character_scope"), dict):
        scope = packet["character_scope"]
    if not speaker or managed and str(managed.get("speaker_id", "")) != speaker:
        if isinstance(horizons_proj, dict) and horizons_proj and (host is None or horizons_source is not None):
            enriched = copy.deepcopy(material)
            enriched["horizons"] = copy.deepcopy(horizons_proj)
            return enriched, (lambda: True) if host is None else (
                lambda: dynamics_horizons.provider(host) is horizons_source
            )
        return material, lambda: True
    sender = getattr(event, "get_sender_id", None)
    if callable(sender) and str(sender()) != speaker:
        return material, lambda: True
    result = copy.deepcopy(material)
    result.pop("learning_context", None)
    if isinstance(horizons_proj, dict) and horizons_proj and (host is None or horizons_source is not None):
        result["horizons"] = copy.deepcopy(horizons_proj)
    else:
        result.pop("horizons", None)
    learned = []

    def guard(*, force: bool = False):
        return True

    projection_status = "unavailable"
    scene_rows = []
    scene_trace = None
    style_rows = []
    style_enabled = False
    current_expression_request = []
    if isinstance(packet, dict) and type(packet.get("schema_version")) is int and packet.get("schema_version") == 1:
        character = managed.get("character", {})
        logical_persona_id = str(
            getattr(persona, "persona_id", "")
            or (scope.get("persona_id") if isinstance(scope, dict) else "")
            or (character.get("persona_id") if isinstance(character, dict) else "")
            or ""
        ).strip()
        native_prompt = str(getattr(persona, "prompt", ""))
        prompt = (
            character["core_prompt"] + "\n" + str(character.get("group_rules", ""))
            if isinstance(character, dict) and isinstance(character.get("core_prompt"), str)
            else native_prompt
        )
        expected = hashlib.sha256((logical_persona_id + "\0" + prompt).encode()).hexdigest()
        expected_native = hashlib.sha256((logical_persona_id + "\0" + native_prompt).encode()).hexdigest()
        same_scope_and_member = (
            packet.get("scope") == getattr(event, "unified_msg_origin", None)
            and packet.get("member") == speaker
            and (not scope or _same_scope(packet.get("character_scope"), scope))
        )
        valid_identity = same_scope_and_member and packet.get("persona") == expected
        source = dynamics_learning.provider(host) if host is not None else None
        authorization = {k: packet.get(k) for k in ("scope", "persona", "member", "baseline", "host_version")}
        expr_authorization = dict(authorization)
        if logical_persona_id:
            expr_authorization["persona_id"] = logical_persona_id
        versions = packet.get("versions", [])

        def source_current():
            if source is None or dynamics_learning.provider(host) is not source:
                return False
            latest = dynamics_learning.read(source, authorization, str(conversation.get("text", "")), scope)
            latest_scope = latest.get("reply_projection", {}).get("character_scope")
            required = "reply_projection_v1" in getattr(source, "learning_capabilities", lambda: {})().get(
                "capabilities", []
            )
            return (
                isinstance(versions, list)
                and all(v in latest["versions"] for v in versions)
                and projection_current(packet, latest, required)
                and (not scope or latest_scope is None or _same_scope(latest_scope, scope))
            )

        if valid_identity and source_current() and isinstance(packet.get("items"), list):
            learned, kept, filtered = filter_learning_items(host, event, packet["items"], scope, speaker, versions)
            if versions or learned:
                learning_check = _CoalescedCheck(lambda: source_current() and filtered() == kept, initial_ok=True)

                def guard(*, force: bool = False):
                    return learning_check(force=force)

            projection_status = "available" if learned else "empty_or_filtered"

        # Scene & expression_style packets bind by logical persona_id (with SHA256 fallback)
        # so prompt text edits or managed core_prompt vs native prompt differences never silence style.
        expr_identity_ok = same_scope_and_member and (
            packet.get("persona") in {expected, expected_native}
            or bool(logical_persona_id and packet.get("persona_id") == logical_persona_id)
        )
        if (valid_identity and source_current()) or (expr_identity_ok and source is not None and dynamics_learning.provider(host) is source):
            scene_packet = packet.get("scene_selection")
            if isinstance(scene_packet, dict):
                from .integrations.scene_learning import current as scene_current
                from .integrations.scene_learning import validate as validate_scene

                try:
                    validate_scene(scene_packet, expr_authorization)
                    if scene_current(source, scene_packet):
                        scene_rows, scene_kept, scene_filtered = filter_learning_items(
                            host, event, scene_packet["items"], scope, speaker, scene_packet["versions"]
                        )
                        base_guard = guard
                        scene_check = _CoalescedCheck(
                            lambda: (
                                dynamics_learning.provider(host) is source
                                and scene_current(source, scene_packet)
                                and scene_filtered() == scene_kept
                            ),
                            initial_ok=True,
                        )

                        def guard(*, force: bool = False):
                            return _invoke_guard(base_guard, force=force) and scene_check(force=force)

                        scene_trace = scene_packet.get("trace")
                except (ValueError, TypeError, KeyError):
                    scene_rows = []
            style_packet = packet.get("expression_selection")
            if isinstance(style_packet, dict):
                from .integrations.expression_style import (
                    corrections as style_corrections,
                )
                from .integrations.expression_style import (
                    current as style_current,
                )
                from .integrations.expression_style import (
                    validate as validate_style,
                )

                try:
                    validate_style(style_packet, expr_authorization)
                    if style_current(source, style_packet):
                        style_enabled = True
                        style_rows, style_kept, style_filtered = filter_learning_items(
                            host, event, style_packet["items"], scope, speaker, style_packet["versions"]
                        )
                        expression_base_guard = guard
                        if style_packet["items"]:
                            style_check = _CoalescedCheck(
                                lambda: (
                                    dynamics_learning.provider(host) is source
                                    and style_current(source, style_packet)
                                    and style_filtered() == style_kept
                                ),
                                initial_ok=True,
                            )

                            def guard(*, force: bool = False):
                                return _invoke_guard(expression_base_guard, force=force) and style_check(force=force)

                        current_expression_request = style_corrections(str(conversation.get("text", "")))
                        if style_rows:
                            scene_trace = style_packet.get("trace")
                except (ValueError, TypeError, KeyError):
                    style_rows = []
    profiles = [row for row in learned if row.get("category") in PROFILE_CATEGORIES]
    other = [row for row in learned if row.get("category") not in PROFILE_CATEGORIES]
    if style_enabled:
        from .integrations.expression_style import budget_examples

        profiles, scene_rows, style_rows = budget_examples(profiles, scene_rows, style_rows)
    result["member_profile"] = {
        "member_id": speaker,
        "status": "ready" if profiles else "no_approved_profile_in_context",
        "source_status": projection_status,
        "items": profiles,
    }
    result.setdefault("source_scope", scope)
    result.setdefault("speaker_id", speaker)
    if other:
        result["learning_context"] = other
    if scene_rows:
        result["scene_patterns"] = scene_rows
        result["scene_trace"] = scene_trace
        result["scene_usage"] = SCENE_GUIDANCE
    if style_rows:
        from .integrations.expression_style import GUIDANCE as EXPRESSION_GUIDANCE

        result["expression_style"] = style_rows
        result["expression_usage"] = EXPRESSION_GUIDANCE
        if any(r.get("category") == "preference" for r in profiles):
            result["expression_usage"] += (
                "当前成员已有的明确交流偏好优先于群体习惯；不采用与其偏好冲突的语气词、玩笑或写法。"
            )
        result["scene_trace"] = scene_trace
    if current_expression_request:
        result["current_expression_request"] = current_expression_request
    corrections = result.get("snapshot", {}).get("humanlike", {}).get("corrections", [])
    result["conversation_adaptation"] = {
        "schema_version": 1,
        "member_id": speaker,
        "personality_locked": True,
        "member_profile_path": "member_profile",
        "shared_context": _shared_context(result, managed, payload, speaker),
        "rhythm": _rhythm(payload, speaker),
        "current_corrections_path": "snapshot.humanlike.corrections" if corrections else None,
    }
    offered = packet.get("items", []) if isinstance(packet, dict) else []
    used = {row["source_id"] for row in profiles}
    result["_reply_usage_omitted"] = [
        {"source_id": row.get("source_id", ""), "reason": "boundary_or_identity_filter"}
        for row in offered
        if isinstance(row, dict) and row.get("category") in PROFILE_CATEGORIES and row.get("source_id") not in used
    ]
    if "horizons" in result and host is not None:
        prior_guard = guard

        def guard(*, force: bool = False):
            return _invoke_guard(prior_guard, force=force) and dynamics_horizons.provider(host) is horizons_source

    return result, guard


def usage(material, omitted=()):
    layer = material.get("conversation_adaptation", {})
    if not isinstance(layer, dict) or layer.get("schema_version") != 1:
        return None
    return {
        "profiles": [
            {k: row.get(k) for k in ("source_id", "category", "revision", "source_umo")}
            for row in material.get("member_profile", {}).get("items", [])
        ],
        "learning": [
            {
                **{k: row.get(k) for k in ("source_id", "category", "revision", "source_umo")},
                **(
                    {
                        "example_ids": [
                            str(v.get("sample_id") or v.get("id") or "")
                            for v in row["value"].get("examples", [])
                            if isinstance(v, dict) and (v.get("sample_id") or v.get("id"))
                        ]
                    }
                    if row.get("category") == "expression_style"
                    else {}
                ),
            }
            for row in [
                *material.get("learning_context", []),
                *material.get("scene_patterns", []),
                *material.get("expression_style", []),
            ]
            if row.get("category") != "social_snapshot"
        ],
        "scene_trace": material.get("scene_trace"),
        "memory_refs": [r["atom_id"] for r in layer.get("shared_context", {}).get("memory_refs", [])],
        "dialogue": bool(layer.get("shared_context", {}).get("dialogue_ref")),
        "rhythm": layer.get("rhythm", {}),
        "personality_locked": layer.get("personality_locked") is True,
        "omitted": list(omitted),
    }


def counts(material):
    layer = material.get("conversation_adaptation", {})
    if not isinstance(layer, dict) or layer.get("schema_version") != 1:
        return None
    shared = layer.get("shared_context", {})
    return {
        "profiles": len(material.get("member_profile", {}).get("items", [])),
        "memory_refs": len(shared.get("memory_refs", [])),
        "dialogue": int(bool(shared.get("dialogue_ref"))),
        "rhythm": int(bool(layer.get("rhythm"))),
        "personality_locked": layer.get("personality_locked") is True,
    }


def measure(contexts, provenance):
    """Count only exact composed material that survived to provider kwargs."""
    result = {"reply_adaptation_stage": "unavailable", "reply_adaptation_counts": None}
    entries = provenance.get("adaptation_entries", {}) if isinstance(provenance, dict) else {}
    if not entries or not isinstance(contexts, list):
        return result
    from .character_view import _LM_MATERIAL_PREFIX, _LM_PART_COUNTERS, _provider_text_parts

    parts = []
    if not _provider_text_parts(contexts, parts, {k: 0 for k in _LM_PART_COUNTERS}):
        return result
    decoder = json.JSONDecoder()
    for text in parts:
        offset = 0
        while True:
            start = text.find(_LM_MATERIAL_PREFIX, offset)
            if start < 0:
                break
            start += len(_LM_MATERIAL_PREFIX)
            try:
                _, length = decoder.raw_decode(text[start:])
            except ValueError:
                offset = start
                continue
            raw = text[start : start + length]
            digest = hashlib.sha256(raw.encode()).hexdigest()
            if digest in entries:
                result = {
                    "reply_adaptation_stage": "provider_kwargs_after_boundaries",
                    "reply_adaptation_counts": entries[digest],
                }
                report = provenance.get("usage_entries", {}).get(digest)
                if isinstance(report, dict):
                    result["reply_usage"] = {**report, "material_hash": digest}
                return result
            offset = start + length
    return {"reply_adaptation_stage": "not_present", "reply_adaptation_counts": None}


def log_measurement(diagnostic):
    value = diagnostic.get("reply_adaptation_counts") if isinstance(diagnostic, dict) else None
    if not isinstance(value, dict) or diagnostic.get("reply_adaptation_stage") != "provider_kwargs_after_boundaries":
        return
    from astrbot.api import logger

    logger.info(
        f"[ChatDynamics] Reply adaptation profiles={value['profiles']} memory_refs={value['memory_refs']} "
        f"dialogue={value['dialogue']} rhythm={value['rhythm']} personality_locked={value['personality_locked']}"
    )


class ReplyGuardProvider:
    """The unmanaged fallback still checks approval and boundary revisions."""

    def __init__(self, provider, guard, provenance, reporter=None, *, stream_guard_interval: float = _STREAM_GUARD_INTERVAL_SECONDS):
        self.provider, self.guard, self.provenance = provider, guard, provenance
        self.reporter = reporter
        self.stream_guard_interval = max(0.0, float(stream_guard_interval))

    def __getattr__(self, name):
        return getattr(self.provider, name)

    def _guard_ok(self, *, force: bool = False) -> bool:
        return _invoke_guard(self.guard, force=force)

    def check(self, kwargs):
        if not self._guard_ok(force=False):
            raise member_boundary.BoundaryCancelled("reply_learning_invalidated")
        diagnostic = measure(kwargs.get("contexts"), self.provenance)
        log_measurement(diagnostic)
        if self.reporter is not None:
            try:
                self.reporter(diagnostic)
            except Exception:
                pass

    async def text_chat(self, *args, **kwargs):
        self.check(kwargs)
        result = await self.provider.text_chat(*args, **kwargs)
        if not self._guard_ok(force=True):
            raise member_boundary.BoundaryCancelled("reply_learning_invalidated")
        return result

    async def text_chat_stream(self, *args, **kwargs):
        self.check(kwargs)
        last_check = time.monotonic()
        stream = self.provider.text_chat_stream(*args, **kwargs)
        try:
            async for response in stream:
                now = time.monotonic()
                if self.stream_guard_interval <= 0.0 or (now - last_check) >= self.stream_guard_interval:
                    if not self._guard_ok(force=True):
                        raise member_boundary.BoundaryCancelled("reply_learning_invalidated")
                    last_check = now
                yield response
            if not self._guard_ok(force=True):
                raise member_boundary.BoundaryCancelled("reply_learning_invalidated")
        finally:
            close = getattr(stream, "aclose", None)
            if close:
                await close()


def report_unmanaged_usage(host, event, diagnostic):
    if (
        not isinstance(diagnostic, dict)
        or diagnostic.get("reply_adaptation_stage") != "provider_kwargs_after_boundaries"
    ):
        return
    usage = diagnostic.get("reply_usage")
    if not isinstance(usage, dict):
        return
    scope = getattr(event, "unified_msg_origin", "")
    member = str(event.get_sender_id())
    trace = usage.get("scene_trace")
    if trace is not None:
        if not isinstance(trace, dict) or trace.get("scope") != scope or trace.get("member") != member:
            return
        turn_id = trace.get("turn_id")
    else:
        if not (usage.get("profiles") or usage.get("learning")):
            return
        extras = getattr(event, "_extras", None)
        turn_id = extras.get("_cd_pipeline_turn_id_v1") if isinstance(extras, dict) else None
    if not scope or not member or not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 256:
        return
    source = dynamics_learning.provider(host) if host is not None else None
    report = getattr(source, "report_reply_usage", None)
    if callable(report):
        report(
            {
                "schema_version": 1,
                **usage,
                "stage": "provider_kwargs_after_boundaries",
                "scope": scope,
                "member": member,
                "turn_id": turn_id,
            }
        )


async def preview_learning_material(host, umo, persona, member, query):
    from types import SimpleNamespace

    source = dynamics_learning.provider(host)
    if source is None:
        raise ValueError("群间学习未就绪")
    result = {
        "available": False,
        "scope": umo,
        "member": member,
        "persona": persona,
        "candidates": [],
        "offered": [],
        "items": [],
        "excluded": [],
        "model_called": False,
        "message_sent": False,
        "character_verified": False,
        "note": "按当前角色、生产数据契约及成员边界验证的学习材料快照；真实回复会在调用模型前再次检查版本。",
    }
    authorization = dict(
        scope=umo,
        persona=persona,
        member=member,
        baseline=host._turn_config_identity(),
        host_version=dynamics_learning.HOST_VERSION,
    )
    try:
        raw = source.get_learning_context(**authorization, query=query, trace=True)
        selected = dynamics_learning.validate_selection(raw, authorization)
    except (ValueError, TypeError, KeyError):
        result["reason"] = "学习材料未通过正式回复的数据契约校验"
        return result
    packet = selected.get("reply_projection", {})
    scope = packet.get("character_scope")
    offered = packet.get("items", [])
    result.update(candidates=raw.get("candidates", []), offered=offered)
    runtimes = {id(r): r for r in getattr(host, "_sessions", {}).values() if getattr(r, "umo", "") == umo}
    runtime = next(iter(runtimes.values())) if len(runtimes) == 1 else None
    if not runtime or not runtime.bot_id:
        result["reason"] = "缺少该群实际运行身份，请等待一条真实消息后重试"
        return result
    if not isinstance(scope, dict) or scope.get("umo") != umo or not all(scope.get(k) for k in SCOPE_KEYS):
        result["reason"] = "当前角色身份快照不完整"
        return result
    try:
        platform = host.context.get_platform_inst(umo.rsplit(":", 2)[0])
        if platform is None:
            raise ValueError("platform unavailable")
        event = SimpleNamespace(
            unified_msg_origin=umo,
            get_platform_id=lambda: umo.rsplit(":", 2)[0],
            get_self_id=lambda: str(runtime.bot_id),
            get_sender_id=lambda: member,
            get_session_id=lambda: umo,
            get_platform_name=lambda: platform.meta().name,
        )
        async with asyncio.timeout(8):
            current_persona = await host.persona_engine.bridge.snapshot(event, record_media=False)
            world = host.integrations.narrative_provider("worldbook")
            character = await world.get_character_context(
                {
                    "platform": scope["platform"],
                    "umo": umo,
                    "persona_id": current_persona.persona_id,
                    "instance_id": current_persona.persona_id,
                },
                None,
            )
        if (
            not isinstance(character, dict)
            or not character.get("available")
            or character.get("disabled")
            or not isinstance(character.get("core_prompt"), str)
        ):
            raise ValueError("character unavailable")
    except Exception:
        result["reason"] = "无法确认当前角色，未将旧快照标记为可注入"
        return result
    expected = hashlib.sha256(
        (
            str(current_persona.persona_id)
            + "\0"
            + character["core_prompt"]
            + "\n"
            + str(character.get("group_rules", ""))
        ).encode()
    ).hexdigest()
    if expected != persona or not _same_scope(character.get("scope"), scope):
        result["reason"] = "当前角色或绑定已变化，请等待真实回合更新学习快照"
        return result
    result["character_verified"] = True
    latest = dynamics_learning.read(source, authorization, query, scope)
    if (
        dynamics_learning.provider(host) is not source
        or not projection_current(packet, latest)
        or not all(v in latest["versions"] for v in selected["versions"])
    ):
        result["reason"] = "读取期间资料版本已变化，请重新预览"
        return result
    policy, _, state = member_boundary.peek(host, event, member, scope=scope)
    if not state.available and (state.required or state.service is not None):
        result["reason"] = "成员边界服务或身份不可用，未确认任何可注入内容"
        return result
    if member_boundary.blocked(policy, purpose="reply"):
        result.update(
            available=True,
            reason="当前成员边界阻止回复",
            excluded=[{"source_id": r["source_id"], "reason": "成员边界禁止回复"} for r in offered],
        )
        return result
    try:
        learned, _, _ = filter_learning_items(host, event, offered, scope, member, selected.get("versions", []))
    except member_boundary.BoundaryCancelled:
        result["reason"] = "成员边界过滤未完成，未确认任何可注入内容"
        return result
    kept = {r["source_id"] for r in learned}
    result.update(
        available=True,
        items=learned,
        boundary="checked" if state.available and not state.disabled else "not_enabled",
        excluded=[
            {"source_id": r["source_id"], "reason": "成员边界或来源完整性过滤"}
            for r in offered
            if r["source_id"] not in kept
        ],
    )
    return result
