"""Contrast topic-specific details with accidental repetitions. Hand specified, no external vocabulary."""

from __future__ import annotations

import json
import re
from pathlib import Path

FOCUS = json.loads(Path(__file__).with_name("focus.json").read_text("utf8"))
STOP = frozenset(FOCUS["stop"])
REF = re.compile(FOCUS["refer"])
NEW = re.compile(FOCUS["new_focus"])
PLACE = re.compile(FOCUS["place"])
ROLES = re.compile(FOCUS["roles"])
ACTION = re.compile(FOCUS["fresh_action"])
CARRY = re.compile(FOCUS["carry"])
CJK = re.compile(r"[\u3400-\u9fff]")


def terms(s):
    return set(CJK.findall(s)) - STOP


def corroborate(q, candidates, rows, scale):
    """Credit independent details across a topic, count one repeated phrase once."""
    raw = q.raw
    if not scale or len(raw) < 5 or len(raw) > 128 or len(candidates) < 2 or "vague" in q.flags:
        return
    marker = bool(REF.search(raw))
    starts = bool(NEW.search(raw))
    changes = bool(ACTION.search(raw))
    words = terms(raw)
    if len(words) < 2:
        return
    topics = {}
    for i, p in enumerate(candidates):
        topics.setdefault(p.tid, []).append(i)
    if len(topics) < 2:
        return
    weights = FOCUS["semantics"]
    place = PLACE.findall(raw)
    roles = ROLES.findall(raw)
    attached = bool(CARRY.search(raw))
    for indices in topics.values():
        # Never give a bonus for the same evidence repeated multiple times.
        if not any(
            rows[i]["uni"] or rows[i]["bi"] or rows[i]["latin"] or rows[i]["sense"] or rows[i]["fix"] for i in indices
        ):
            continue
        lines = list(dict.fromkeys(candidates[i].enc.raw for i in indices))
        overlap = set()
        support = 0
        for line in lines:
            shared = words.intersection(line)
            if shared:
                support += 1
            overlap.update(shared)
        n = len(overlap)
        max_span = 0
        if n:
            # Find how much of the shared information fits in a single common phrase.
            for start, c in enumerate(raw):
                if c not in overlap:
                    continue
                end = start + 1
                cover = {c}
                while end < len(raw) and end - start < 32 and any(raw[start : end + 1] in line for line in lines):
                    if raw[end] in overlap:
                        cover.add(raw[end])
                    end += 1
                max_span = max(max_span, len(cover))
                if max_span == n:
                    break
        independent = n - max_span
        common_place = any(t in line for t in place for line in lines)
        common_role = any(t in line for t in roles for line in lines)
        distinct = independent >= 2 or (independent >= 1 and n >= 3 and support >= 2)
        weight = 0.0
        phrase = any(rows[i]["bi"] for i in indices)
        if (
            n >= 3
            and distinct
            and (marker or (support > 1 and n >= 4))
            and not (starts or changes)
            and (phrase or n >= 4 or len(indices) >= 2 and support >= 2)
        ):
            weight += weights["pieces"] + min(1.25, 0.3 * (n - 3) + 0.3 * (support - 1))
        elif n >= 2 and independent and support > 1 and marker and not (starts or changes):
            weight += weights["sparse"]
        if n >= 3 and max_span >= 2 and independent and marker and not (starts or changes):
            weight += 0.46
        if n >= 2 and (independent == 0 or n <= 2) and len(words) >= 4 and not marker:
            weight += weights["weak"]
        if n >= 1 and (starts or changes) and n <= max_span + 1 and not (attached and independent and not starts):
            weight += weights["new_action"]
        if (
            (common_place or common_role)
            and n <= max_span + 1
            and (starts or changes or not marker)
            and not (attached or marker)
        ):
            weight += weights["context_only"]
        if (starts and changes or common_role and changes) and n <= max_span + 2:
            weight += weights["new_action"]
        if n == 2 and independent == 0 and marker and support == 1 and not attached:
            weight += weights["single"]
        if n <= 1 and not marker and not starts and len(words) >= 4:
            weight += weights["single"]
        for i in indices:
            v = rows[i]
            if v["incoming"] or v["direct"] or v["third"] or v["qa"] or v["fix"] or v["bridge"]:
                continue
            if v["answer"] >= 3.5 or v["named_entity"] or v["identical"] or v["latin"]:
                continue
            gain = weight
            if gain > 0 and (v["other_issue"] or v["conflicts"] or v["incompatible"] or v["shift_act"]):
                gain = 0
            if gain:
                v["topic_bonus"] = v.get("topic_bonus", 0.0) + gain * scale
                v["separate_details"] = gain > 0
                v["incidental_match"] = gain < 0
