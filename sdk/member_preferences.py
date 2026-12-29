"""Per-sender controls. Never take the identity or destination from message text."""
from __future__ import annotations

import json
import threading
import time
from typing import Any

_DEFAULTS = {"remember": True, "chronicle": True, "proactive": True, "steam": True, "brief": False}
_DENY = {key: False for key in _DEFAULTS}


def _shared(hub: Any = None) -> Any:
    if hub is not None:
        return hub
    from .hub import get_hub
    return get_hub()


def _active(hub: Any, attr: str) -> Any:
    binding = getattr(hub, attr, None)
    if binding is not None and not binding[0].disposed:
        return binding[1]
    return None


def get_preferences(umo: str, user_id: str, *, hub: Any = None) -> dict[str, bool]:
    """Return a fresh snapshot. Explicit opt-outs remain local to the exact UMO."""
    state = _active(_shared(hub), "_member_controls")
    if state is None:
        return dict(_DEFAULTS)
    return state.read(umo, user_id)


def excluded_users(umo: str, key: str = "remember", *, hub: Any = None) -> set[str]:
    state = _active(_shared(hub), "_member_controls")
    return state.excluded(umo, key) if state is not None else set()


def bind_chronicle(handle: Any, callback: Any) -> None:
    """Synchronize independently of extension load order. This does not undo /隐私隐藏."""
    hub = handle.hub
    hub._chronicle_controls = (handle, callback)
    state = _active(hub, "_member_controls")
    if state is not None:
        state.sync()


class MemberControls:
    def __init__(self, handle: Any, store: Any) -> None:
        self.store, self.hub = store, handle.hub
        self._lock = threading.RLock()
        # Order writes and hook replay without holding the read lock across Memory I/O.
        self._changes = threading.RLock()
        self._values: dict[str, dict[str, dict[str, bool]]] = {}
        store.execute("""CREATE TABLE IF NOT EXISTS member_controls (
            umo TEXT NOT NULL, member TEXT NOT NULL, choices TEXT NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (umo,member))""")
        store.execute("""CREATE TABLE IF NOT EXISTS member_control_requests (
            umo TEXT NOT NULL, member TEXT NOT NULL, message_id TEXT NOT NULL,
            PRIMARY KEY (umo,member,message_id)) WITHOUT ROWID""")
        for row in store.fetchall("SELECT umo,member,choices FROM member_controls"):
            try:
                data = json.loads(row["choices"])
                if not isinstance(data, dict) or not all(isinstance(v, bool) for v in data.values()):
                    raise ValueError("Invalid preference")
                data = {k: data.get(k, v) for k, v in _DEFAULTS.items()}
            except (TypeError, ValueError):
                data = dict(_DENY)
            self._values.setdefault(row["umo"], {})[row["member"]] = data
        self.hub._member_controls = (handle, self)
        self.sync()

    def read(self, umo: str, member: str) -> dict[str, bool]:
        with self._lock:
            return dict(self._values.get(str(umo), {}).get(str(member), _DEFAULTS))

    def excluded(self, umo: str, key: str) -> set[str]:
        with self._lock:
            return {uid for uid, v in self._values.get(umo, {}).items() if not v.get(key, True)}

    def sync(self) -> None:
        with self._changes:
            self._sync()

    def _sync(self) -> None:
        callback = _active(self.hub, "_chronicle_controls")
        if callback is not None:
            with self._lock:
                rows = [(umo, member, val["chronicle"] and val["remember"])
                        for umo, members in self._values.items() for member, val in members.items()]
            for item in rows:
                callback(*item)

    def update(self, umo: str, member: str, patch: dict[str, bool]) -> dict[str, bool]:
        with self._changes:
            result = self._update(str(umo or "").strip(), str(member or "").strip(), patch)
            assert result is not None
            return result

    def apply_message(self, umo: str, member: str, message_id: str, patch: dict[str, bool]) -> bool:
        """A reconnect may deliver an old opt-in after a newer opt-out."""
        with self._changes:
            return self._update(umo.strip(), member.strip(), message_id=message_id.strip(), patch=patch) is not None

    def _update(self, umo: str, member: str, patch: dict[str, bool], message_id: str = "") -> dict[str, bool] | None:
        if not umo or not member or len(umo) > 1024 or len(member) > 256:
            raise ValueError("请在有明确身份和会话的消息中设置偏好。")
        if not patch or any(k not in _DEFAULTS or type(v) is not bool for k, v in patch.items()):
            raise ValueError("未知的偏好设置。")
        with self._lock:
            with self.store.transaction() as conn:
                if message_id and not conn.execute(
                    "INSERT INTO member_control_requests VALUES(?,?,?) ON CONFLICT DO NOTHING",
                    (umo, member, message_id),
                ).rowcount:
                    return None
                effective = {**self.read(umo, member), **patch}
                conn.execute(
                    "INSERT OR REPLACE INTO member_controls(umo,member,choices,updated_at) VALUES(?,?,?,?)",
                    (umo, member, json.dumps(effective), time.time()),
                )
            self._values.setdefault(umo, {})[member] = effective
        callback = _active(self.hub, "_chronicle_controls")
        if callback is not None:
            callback(umo, member, effective["chronicle"] and effective["remember"])
        return dict(effective)
