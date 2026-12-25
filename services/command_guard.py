"""Host-aware command detection and event finalization guards for AstrBot pipelines."""

from __future__ import annotations

import re
from typing import Any

# Symbolic command prefixes (e.g. "/", "!", "！", ".", "#", "$"), excluding natural-language wake words.
_SYMBOLIC_PREFIX_RE = re.compile(r"^[^\w\s]+$")
# Leading @mention text that some adapters or users include before a command, e.g. "@bot /help".
_LEADING_AT_TEXT_RE = re.compile(r"^(?:@\S+\s+)+")
# Valid first command token after a prefix: "?"/"？" or word-starting command name (ASCII/CJK/digits),
# rejecting kaomojis like "/w\\", "/(=ω=)\\", "/_\\", and file paths like "/etc/hosts".
_VALID_CMD_TOKEN_RE = re.compile(r"^(?:[?？]|[^\W_][\w\-.:]*)$")
_COMMAND_FILTER_NAMES = frozenset({"CommandFilter", "CommandGroupFilter"})


def is_symbolic_prefix(prefix: str) -> bool:
    """Return True if *prefix* is a non-empty punctuation/symbol prefix (not a natural-language wake word)."""
    clean = str(prefix or "").strip()
    return bool(clean) and bool(_SYMBOLIC_PREFIX_RE.match(clean))


def get_consumed_wake_prefix(event: Any) -> str:
    """Read AstrBot's `_consumed_wake_prefix` extra set by WakingCheckStage when a wake_prefix was stripped."""
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            val = get_extra("_consumed_wake_prefix")
            if isinstance(val, str):
                return val
        except Exception:
            pass
    extras = getattr(event, "_extras", None)
    if isinstance(extras, dict):
        val = extras.get("_consumed_wake_prefix")
        if isinstance(val, str):
            return val
    return ""


def has_activated_command_handler(event: Any) -> bool:
    """Return True if AstrBot WakingCheckStage already matched a CommandFilter / CommandGroupFilter handler."""
    handlers: Any = None
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            handlers = get_extra("activated_handlers")
        except Exception:
            handlers = None
    if handlers is None:
        extras = getattr(event, "_extras", None)
        if isinstance(extras, dict):
            handlers = extras.get("activated_handlers")
    if not isinstance(handlers, (list, tuple)):
        return False
    for handler in handlers:
        filters = getattr(handler, "event_filters", None)
        if not isinstance(filters, (list, tuple)):
            continue
        for flt in filters:
            if type(flt).__name__ in _COMMAND_FILTER_NAMES:
                return True
    return False


def collect_command_prefixes(context: Any = None, *, umo: str = "", command_prefix: str = "/") -> tuple[str, ...]:
    """Collect active command prefixes from plugin config and AstrBot host `wake_prefix` settings."""
    prefixes: list[str] = []

    def _add(p: Any, *, allow_word: bool = False) -> None:
        if not isinstance(p, str):
            return
        s = p.strip()
        if not s:
            return
        if allow_word or is_symbolic_prefix(s):
            if s not in prefixes:
                prefixes.append(s)

    _add(command_prefix, allow_word=True)
    _add("/", allow_word=True)

    if context is not None:
        get_cfg = getattr(context, "get_config", None)
        if callable(get_cfg):
            cfg = None
            try:
                cfg = get_cfg(umo=umo) if umo else get_cfg()
            except TypeError:
                try:
                    cfg = get_cfg()
                except Exception:
                    cfg = None
            except Exception:
                cfg = None
            if cfg is not None:
                raw_wake = cfg.get("wake_prefix") if hasattr(cfg, "get") else None
                if isinstance(raw_wake, (list, tuple, set)):
                    for item in raw_wake:
                        _add(item, allow_word=False)
                elif isinstance(raw_wake, str):
                    _add(raw_wake, allow_word=False)

    # Match longer prefixes first to avoid partial prefix ambiguity.
    prefixes.sort(key=len, reverse=True)
    return tuple(prefixes)


def _match_command_after_prefix(rest: str, prefix: str) -> bool:
    """Return True if *rest* (text immediately following *prefix*) looks like a command invocation."""
    if not rest:
        # Bare prefix (e.g. lone "/") is not normal conversation.
        return True
    # Repeated single-char prefix such as "//", "///", "///w///", "...", "!!!" is kaomoji/comment, not a command.
    if len(prefix) == 1 and rest[0] == prefix:
        return False
    trimmed = rest.lstrip()
    if not trimmed:
        return True
    if len(prefix) == 1 and trimmed[0] == prefix:
        return False
    first_token = trimmed.split(None, 1)[0]
    return bool(_VALID_CMD_TOKEN_RE.match(first_token))


def is_command_text(text: str, *, prefixes: tuple[str, ...] = ("/",)) -> bool:
    """Return True if raw message text begins with a command prefix (including optional leading @mention)."""
    clean = str(text or "").strip()
    if not clean:
        return False
    candidates = [clean]
    stripped_at = _LEADING_AT_TEXT_RE.sub("", clean).strip()
    if stripped_at and stripped_at != clean:
        candidates.append(stripped_at)
    for cand in candidates:
        for pref in prefixes:
            if pref and cand.startswith(pref):
                if _match_command_after_prefix(cand[len(pref) :], pref):
                    return True
    return False


def _leading_plain_text(event: Any) -> str:
    """Return the first non-empty Plain component text after leading At/Reply segments."""
    comps: list[Any] = []
    get_msgs = getattr(event, "get_messages", None)
    if callable(get_msgs):
        try:
            comps = list(get_msgs() or ())
        except Exception:
            comps = []
    else:
        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            comps = list(getattr(msg_obj, "message", ()) or ())
    for comp in comps:
        cname = type(comp).__name__.lower()
        if cname in {"at", "atall", "reply"}:
            continue
        if cname == "plain":
            txt = str(getattr(comp, "text", "") or "").strip()
            if txt:
                return txt
            continue
        break
    return ""


def is_command_event(event: Any, *, context: Any = None, command_prefix: str = "/") -> bool:
    """Detect whether an AstrMessageEvent is a command, even after WakingCheckStage stripped `wake_prefix`."""
    if has_activated_command_handler(event):
        return True

    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    prefixes = collect_command_prefixes(context, umo=umo, command_prefix=command_prefix)
    cur_text = str(getattr(event, "message_str", "") or "").strip()

    # 1. AstrBot WakingCheckStage strips matched wake_prefix from event.message_str and records _consumed_wake_prefix.
    consumed = get_consumed_wake_prefix(event).strip()
    if consumed and (consumed in prefixes or is_symbolic_prefix(consumed)):
        msg_obj = getattr(event, "message_obj", None)
        raw_obj_text = str(getattr(msg_obj, "message_str", "") or "").strip() if msg_obj is not None else ""
        if raw_obj_text and raw_obj_text.startswith(consumed):
            if _match_command_after_prefix(raw_obj_text[len(consumed) :], consumed):
                return True
        elif _match_command_after_prefix(cur_text, consumed):
            return True

    # 2. Check current message_str (covers non-stripped prefixes, wake_prefix=[], or direct calls).
    if is_command_text(cur_text, prefixes=prefixes):
        return True

    # 3. Check unmodified message_obj.message_str (preserved by AstrBot adapters before WakingCheckStage stripping).
    msg_obj = getattr(event, "message_obj", None)
    raw_obj_text = str(getattr(msg_obj, "message_str", "") or "").strip() if msg_obj is not None else ""
    if raw_obj_text and raw_obj_text != cur_text and is_command_text(raw_obj_text, prefixes=prefixes):
        return True

    # 4. Check leading Plain segment after At/Reply (covers "@bot /cmd", "@other_bot /cmd", "[Reply] /cmd").
    lead_plain = _leading_plain_text(event)
    if lead_plain and is_command_text(lead_plain, prefixes=prefixes):
        return True

    return False


def resolve_display_text(event: Any) -> str:
    """Return message text for scheduler ingestion, restoring any wake_prefix stripped by WakingCheckStage."""
    cur_text = str(getattr(event, "message_str", "") or "").strip()
    consumed = get_consumed_wake_prefix(event).strip()
    if consumed:
        msg_obj = getattr(event, "message_obj", None)
        raw_obj_text = str(getattr(msg_obj, "message_str", "") or "").strip() if msg_obj is not None else ""
        if raw_obj_text:
            return raw_obj_text
        if cur_text:
            return f"{consumed}{cur_text}" if is_symbolic_prefix(consumed) else f"{consumed} {cur_text}"
        return consumed
    return cur_text


def stop_command_event(event: Any) -> None:
    """Finalize a handled command event after yielding its reply so no downstream LLM or handler runs."""
    suppress_fn = getattr(event, "should_call_llm", None)
    if callable(suppress_fn):
        try:
            suppress_fn(True)
        except Exception:
            pass
    elif hasattr(event, "call_llm"):
        try:
            event.call_llm = True
        except Exception:
            pass
    stop_fn = getattr(event, "stop_event", None)
    if callable(stop_fn):
        try:
            stop_fn()
        except Exception:
            pass
