"""Action-dependent local decoding. Runtime checks still own every permission."""
from __future__ import annotations

from typing import Any

from .autonomy_gate import choice_id, intent_allows_group


def choice_format(groups: list, intents: list, threads: list, actions: list, project_ids: set[str]) -> dict:
    """Build from actual candidates, never by interpreting free-form material."""
    choices = []
    reason = {"type": "string", "maxLength": 140}
    minutes = {"type": "integer", "minimum": 5, "maximum": 720}
    thought = {"type": "string", "minLength": 1, "maxLength": 160}

    def enums(values):
        return {"type": "string", "enum": sorted(set(values))}

    def branch(action: str, **fields: Any) -> None:
        props = {"action": {"const": action}, **fields, "reason": reason}
        choices.append({"type": "object", "additionalProperties": False, "properties": props,
                        "required": list(props)})

    branch("stay")
    branch("rest")
    if threads:
        branch("pursue", thread_id=enums(str(t["thread_id"]) for t in threads))
    if groups:
        group_id = enums(choice_id(g, groups) for g in groups)
        branch("observe", group_id=group_id)
        branch("speak", group_id=group_id, new_thought=thought)
        branch("defer", group_id=group_id, new_thought=thought, defer_minutes=minutes)
        by_scope: dict[tuple, list] = {}
        for item in intents[:10]:
            targets = tuple(choice_id(g, groups) for g in groups
                            if intent_allows_group(item, umo=g["umo"], group_id=g["group_id"]))
            if targets:
                by_scope.setdefault(targets, []).append(str(item["intent_id"]))
        offered = [i for rows in by_scope.values() for i in rows]
        if offered:
            branch("drop", intent_id=enums(offered))
            branch("defer", intent_id=enums(offered), defer_minutes=minutes)
        for targets, ids in by_scope.items():
            branch("speak", group_id=enums(targets), intent_id=enums(ids))
    for act in actions:
        name = act["name"]
        fields = {"action_name": {"const": name}}
        if name == "continue_project":
            if not project_ids:
                continue
            fields["project_id"] = enums(project_ids)
        if act.get("needs_query"):
            fields["action_query"] = {"type": "string", "minLength": 1,
                                      "maxLength": 800 if name == "continue_project" else 120}
        branch("act", **fields)
    return {"type": "json_schema", "json_schema": {"name": "autonomy_choice", "strict": True,
                                                   "schema": {"anyOf": choices}}}


def reserve_for_growth(service: Any, pid: str, now: float, left: int) -> bool:
    """Spend within the original rolling cap, including incomplete writes and chained steps."""
    t = service.tuning
    if (not t.get("autonomy_agency_enabled") or not t.get("autonomy_growth_enabled")
            or service.mode() != "live" or not t.get("autonomy_actions_write_enabled")):
        return False
    reserve = min(3, max(0, int(t.get("autonomy_agency_reserve", 1))))
    if not reserve or left > reserve:
        return False
    row = service.store.fetchone(
        "SELECT count(*) n FROM autonomy_cycles WHERE persona_id=? AND mode='live' AND created_at>=? "
        "AND trigger='growth' AND (action='grow' OR reason='action_incomplete')", (pid, now - 86400),
    )
    return left <= reserve - int(row["n"])
