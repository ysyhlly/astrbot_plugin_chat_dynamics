"""Small pure helpers shared by graph routing."""

from __future__ import annotations

import json
import re

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def unwrap_fenced_json(text: str) -> str:
    raw = (text or "").strip()
    m = _FENCED_JSON_RE.search(raw)
    return m.group(1).strip() if m else raw


def topic_count(documents: list[str]) -> int:
    """Appended utterance candidates must never compete in the discussion margin."""
    for i, doc in enumerate(documents):
        if json.loads(doc).get("recipient") is True:
            return i
    return len(documents)


def compress_topic_documents(documents: list[str]) -> list[str]:
    """Preserve one document per candidate, with each original utterance only once."""
    result = []
    for document in documents:
        item = json.loads(document)
        summary, recent = item["discussion"], item["recent"]
        if not isinstance(summary, str) or not isinstance(recent, list) or not all(isinstance(v, str) for v in recent):
            raise ValueError("Invalid discussion fields")
        lines = list(dict.fromkeys(v.strip() for v in (summary, *recent) if v.strip()))
        if not lines:
            raise ValueError("Missing discussion text")
        result.append("\n".join(lines))
    return result


def distinct_topic_match(text: str, documents: list[str], scores: list[dict]) -> bool:
    """A cross-encoder's high score alone is insufficient for shared names or vague replies."""
    first, second = sorted(scores, key=lambda row: row["relevance_score"], reverse=True)[:2]
    if second["relevance_score"] > 0.10 or first["relevance_score"] - second["relevance_score"] < 0.50:
        return False
    query, best = text.casefold(), documents[first["index"]].casefold()
    # Do not count two overlapping pairs in one name as two independent matches.
    # Check separation in both messages, allowing a reversed word order.
    seen: dict[str, tuple[int, int, int]] = {}
    for i in range(len(query) - 1):
        pair = query[i:i + 2]
        if not pair.isalnum() or pair in seen:
            continue
        start = best.find(pair)
        if start < 0:
            continue
        end = best.rfind(pair)
        if any(i - j >= 2 and (end - left >= 2 or right - start >= 2) for j, left, right in seen.values()):
            return True
        seen[pair] = i, start, end
    return False
