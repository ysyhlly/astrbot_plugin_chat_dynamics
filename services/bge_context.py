"""Preserve the current speaker, quote and recipients in the short BGE window."""
from __future__ import annotations

import json


def bge_state(state):
    if not isinstance(state, dict) or not isinstance(state.get("conversation"), dict) or "routing" not in state:
        return state
    conv = state["conversation"]
    hist = conv.get("history")
    if not isinstance(hist, list) or not hist:
        return state
    # A conservative JSON size prefilter for this model, not a token count. Preserve the newest turns first.
    def cost(history):
        head = {"conversation": {**conv, "history": history}, "routing": state["routing"]}
        return len(json.dumps(head, ensure_ascii=False, separators=(",", ":")))
    if cost(hist) <= 480:
        return state
    # The codec already limits this list to eight messages. Never trim the current text or the quote.
    while hist:
        hist = hist[1:]
        if cost(hist) <= 480:
            break
    return {**state, "conversation": {**conv, "history": hist}}
