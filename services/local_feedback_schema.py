"""Bound Gemma decoding to the current feedback batch. Never copy sample prose into grammar."""
from __future__ import annotations

import json


def _object(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _text(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def feedback_format(prompt: str) -> dict | None:
    # Legacy callers with no batch contract retain json_object.
    try:
        payload = json.loads(prompt)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or "output_limits" not in payload:
        return None
    limits = payload["output_limits"]
    cases = payload.get("cases")
    if (not isinstance(limits, dict) or type(limits.get("compact")) is not bool
            or type(limits.get("allow_global")) is not bool
            or not isinstance(cases, list) or not 1 <= len(cases) <= 30):
        raise ValueError("Invalid feedback batch")
    ids, members = [], set()
    for case in cases:
        if not isinstance(case, dict) or type(case.get("id")) is not int or not 0 < case["id"] < 2**63:
            raise ValueError("Invalid feedback source")
        ids.append(case["id"])
        member = case.get("target_member_id")
        if isinstance(member, str) and 0 < len(member) <= 120 and member.isprintable() and member == member.strip():
            members.add(member)
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate feedback source")
    compact = limits["compact"]
    global_ok = limits["allow_global"] and len(members) >= 2

    def bucket(global_scope=False):
        fields = {
            "lesson_key": _text(24),
            "kind": {"type": "string", "enum": ["do", "avoid", "rhythm", "tone"]},
        }
        if not global_scope:
            fields["member_id"] = {"type": "string", "enum": ["", *sorted(members)]}
        item = _object(
            **fields, situation=_text(16 if compact else 24), guidance=_text(16 if compact else 40),
            confidence={"type": "number", "enum": [i / 100 for i in range(101)]},
            source_feedback_ids={
                "type": "array", "minItems": 2 if global_scope else 1, "maxItems": min(4, len(ids)),
                "items": {"type": "integer", "enum": ids}, "uniqueItems": True,
            },
        )
        return {"type": "array", "minItems": 0, "maxItems": 1, "items": item}

    # Literal [] also works with grammar converters that ignore maxItems=0.
    empty = {"type": "array", "const": []}
    group = bucket()
    shared = bucket(True) if global_ok else empty
    if compact and global_ok:
        schema = {"anyOf": [
            _object(group_lessons=group, persona_global_lessons=empty),
            _object(group_lessons=empty, persona_global_lessons=shared),
        ]}
    else:
        schema = _object(group_lessons=group, persona_global_lessons=shared)
    return {"type": "json_schema", "json_schema": {"name": "feedback_distill", "strict": True, "schema": schema}}
