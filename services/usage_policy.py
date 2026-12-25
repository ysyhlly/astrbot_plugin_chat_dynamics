"""Synchronous, local-day SDK telemetry and deferrable-job admission."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import time
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from . import host_providers as hp

_DEFAULT = {
    "global": {"tokens": 0, "cost": 0}, "per_umo": {"tokens": 0, "cost": 0},
    "overrides": {}, "near_ratio": 0.8, "cooldown_seconds": 300, "prices": [],
}


def _require(condition):
    if not condition:
        raise ValueError("Invalid usage policy settings")


def _number(value, *, integer=False):
    _require(type(value) in ((int,) if integer else (int, float)) and 0 <= value <= 10**15 and math.isfinite(value))


def _key(value):
    _require(isinstance(value, str) and value.strip() == value and 0 < len(value) <= 512)


def _validate(cfg):
    _require(cfg.keys() == _DEFAULT.keys())
    _number(cfg["near_ratio"])
    _require(0 < cfg["near_ratio"] < 1)
    _number(cfg["cooldown_seconds"], integer=True)
    _require(0 < cfg["cooldown_seconds"] <= 86400)
    _require(isinstance(cfg["overrides"], dict) and isinstance(cfg["prices"], list))
    for umo in cfg["overrides"]:
        _key(umo)
    for limit in (cfg["global"], cfg["per_umo"], *cfg["overrides"].values()):
        _require(isinstance(limit, dict) and limit.keys() == {"tokens", "cost"})
        _number(limit["tokens"], integer=True)
        _number(limit["cost"])
    pairs = set()
    required = {"provider_id", "model", "input", "output"}
    for price in cfg["prices"]:
        _require(isinstance(price, dict) and required <= price.keys() <= required | {"cached"})
        pair = price["provider_id"], price["model"]
        for key in pair:
            _key(key)
        _require(pair not in pairs)
        pairs.add(pair)
        for key in ("input", "output", "cached"):
            if key in price:
                _number(price[key])


def _settings(conn):
    row = conn.execute("SELECT value FROM usage_settings WHERE key='config'").fetchone()
    return json.loads(row[0]) if row else json.loads(json.dumps(_DEFAULT))


def _window(now):
    date = dt.date.fromtimestamp(now)
    start = dt.datetime.combine(date, dt.time())
    return date.isoformat(), start.timestamp(), (start + dt.timedelta(days=1)).timestamp()


def _price(rec, prices):
    reported = getattr(rec, "reported_total_tokens", None)
    if getattr(rec, "total_source", "") == "inconsistent" or (reported is not None and reported != rec.total_tokens):
        return None
    if rec.cached_tokens is not None and not 0 <= rec.cached_tokens <= rec.prompt_tokens:
        return None
    if not rec.total_tokens or rec.total_tokens != rec.prompt_tokens + rec.completion_tokens:
        return None
    for rate in prices:
        if (rate["provider_id"], rate["model"]) != (rec.provider_id, rec.model):
            continue
        cached = rec.cached_tokens
        if cached and "cached" not in rate:
            return None
        if cached is None and rec.prompt_tokens and rate.get("cached", rate["input"]) != rate["input"]:
            return None
        return ((rec.prompt_tokens - (cached or 0)) * rate["input"] +
                (cached or 0) * rate.get("cached", 0) + rec.completion_tokens * rate["output"]) / 1e6
    return None


def _resolve(context, rec):
    if rec.call_type == "embed":
        prov = hp.resolve_embedding_provider(context, rec.provider_id)
    elif rec.provider_id:
        prov = hp._find_provider_instance(context, rec.provider_id)
    else:
        return
    if prov is None:
        return
    if rec.call_type == "embed":
        rec.provider_id = hp._provider_id_of(prov) or rec.provider_id
    url = hp._extract_provider_base_url(prov)
    if url:
        host = urlsplit(url if "://" in url else "http://" + url).hostname
        if host:
            local = host.rstrip(".") in hp._LOCAL_HOSTS or host == "astrbot-rerank-sidecar"
            rec.locality = "local" if local else "remote"
    if not rec.model:
        cfg = getattr(prov, "provider_config", None) or {}
        mc = cfg.get("model_config") or {}
        for name in (getattr(prov, "model", None), getattr(prov, "model_name", None), cfg.get("model"), mc.get("model")):
            if isinstance(name, str) and name.strip():
                rec.model = name.strip()
                break


def _budget(cfg, stats, umo=""):
    limit = cfg["overrides"].get(umo, cfg["per_umo"]) if umo else cfg["global"]
    tokens, cost = stats["background_tokens"], stats["background_cost"]
    ratio = max(tokens / limit["tokens"] if limit["tokens"] else 0,
                (cost or 0) / limit["cost"] if limit["cost"] else 0)
    if math.isclose(ratio, 1, rel_tol=1e-12):
        ratio = 1
    state = "normal" if any(limit.values()) else "unlimited"
    if ratio >= cfg["near_ratio"] or math.isclose(ratio, cfg["near_ratio"], rel_tol=1e-12):
        state = "paused" if ratio >= 1 else "near"
    return {**limit, "used_tokens": tokens, "used_cost": cost, "ratio": ratio, "state": state,
            "unknown_cost_calls": stats["background_unknown_cost_calls"]}


_BG = """
    COALESCE(SUM(CASE WHEN background=1 THEN total_tokens END),0) background_tokens,
    SUM(CASE WHEN background=1 THEN estimated_cost END) background_cost,
    COUNT(CASE WHEN background=1 AND estimated_cost IS NULL THEN 1 END) background_unknown_cost_calls
"""
_AGG = _BG + """,
    COUNT(*) calls, COUNT(CASE WHEN ok=1 THEN 1 END) success_calls, COUNT(CASE WHEN ok=0 THEN 1 END) error_calls,
    COUNT(CASE WHEN estimated=1 THEN 1 END) estimated_calls,
    COUNT(CASE WHEN usage_source='legacy' THEN 1 END) legacy_calls,
    COUNT(CASE WHEN total_source='inconsistent' THEN 1 END) inconsistent_total_calls,
    COUNT(CASE WHEN usage_source='unknown' OR total_tokens=0 THEN 1 END) unknown_usage_calls,
    COALESCE(SUM(prompt_tokens),0) prompt_tokens, COALESCE(SUM(completion_tokens),0) completion_tokens,
    COALESCE(SUM(total_tokens),0) total_tokens, COALESCE(SUM(cached_tokens),0) cached_tokens,
    COUNT(cached_tokens) cache_known_calls,
    1.0*SUM(cached_tokens)/NULLIF(SUM(CASE WHEN cached_tokens IS NOT NULL THEN prompt_tokens END),0) cache_hit_ratio,
    COALESCE(SUM(CASE WHEN estimated=1 THEN total_tokens END),0) estimated_tokens,
    COALESCE(SUM(CASE WHEN estimated=0 THEN total_tokens END),0) reported_tokens,
    SUM(estimated_cost) estimated_cost, COUNT(*)-COUNT(estimated_cost) unknown_cost_calls
"""
_WHERE = " FROM token_usage_log WHERE created_at>=? AND created_at<=?"


def _current(conn, cfg, start, now, umo=""):
    sql = "SELECT " + _BG + _WHERE + " AND background=1"
    params = [start, now]
    if umo:
        sql += " AND umo=?"
        params.append(umo)
    return _budget(cfg, conn.execute(sql, params).fetchone(), umo)


def _messages(stats, count):
    partial = bool(stats["legacy_calls"] or (stats["calls"] and not count))
    valid = count and not partial
    cost = stats["estimated_cost"]
    stats.update(messages=count, message_coverage="partial" if partial else "tracked",
                 tokens_per_1k_messages=stats["total_tokens"] * 1000 / count if valid else None,
                 cost_per_1k_messages=(cost or 0) * 1000 / count if valid and not stats["unknown_cost_calls"] else None)
    return stats


class UsagePolicy:
    def __init__(self, token_store, context):
        self.store = token_store
        self.context = context
        self.gateway = None

    def bind(self, gateway):
        if self.gateway is not gateway:
            self.close()
        self.store.bind_usage_policy(self)
        gateway.bind_usage_policy(self)
        self.gateway = gateway

    def close(self):
        if self.gateway is not None:
            self.store.bind_usage_policy(None, expected=self)
            self.gateway.bind_usage_policy(None, expected=self)
            self.gateway = None

    def settings(self) -> dict:
        with self.store.usage_transaction() as conn:
            return _settings(conn)

    def configure(self, payload: dict) -> dict:
        _require(isinstance(payload, dict))
        with self.store.usage_transaction(write=True) as conn:
            cfg = {**_settings(conn), **payload}
            _validate(cfg)
            encoded = json.dumps(cfg, allow_nan=False)
            conn.execute("INSERT OR REPLACE INTO usage_settings VALUES ('config',?)", (encoded,))
            return json.loads(encoded)

    def note_message(self, umo, msg_id):
        scope = str(umo or "").strip()
        key = "" if msg_id is None else str(msg_id).strip()
        if not scope or not key:
            return
        digest = hashlib.sha256(key.encode()).digest()
        with self.store.usage_transaction(write=True) as conn:
            date = dt.date.fromtimestamp(time.time())
            day = date.isoformat()
            conn.execute("INSERT OR IGNORE INTO usage_messages VALUES (?,?,?)", (day, scope, digest))
            last = conn.execute("SELECT value FROM usage_settings WHERE key='pruned'").fetchone()
            if not last or last[0] != day:
                cutoff = (date - dt.timedelta(days=30)).isoformat()
                conn.execute("DELETE FROM usage_messages WHERE day<?", (cutoff,))
                conn.execute("DELETE FROM usage_cooldown WHERE day<?", (cutoff,))
                conn.execute("INSERT OR REPLACE INTO usage_settings VALUES ('pruned',?)", (day,))

    def enrich(self, rec):
        with suppress(Exception):
            _resolve(self.context, rec)
        rec.estimated_cost = _price(rec, self.settings()["prices"])
        if rec.call_type in {"decision", "recipient"}:
            rec.background = False

    def record(self, rec, listener):
        self.enrich(rec)
        if listener != self.store.record:
            self.store.record(rec)

    @staticmethod
    def job_scope(owner, name, deferrable_umo=None):
        if isinstance(deferrable_umo, str):
            return deferrable_umo.strip()
        kind, _, tail = name.partition(":")
        if owner == "dynamics_memory" and kind in {"memory-extract", "feedback", "impression"}:
            return tail.rpartition(":")[0] if kind == "impression" else tail
        if owner == "dynamics_world" and kind in {"world_idle_read", "world_schedule"}:
            return ""
        if owner == "visual_media" and name in {"visual_media:persona_review", "visual_media:persona_retry"}:
            return ""
        return None

    def admit(self, umo):
        with self.store.usage_transaction(write=True) as conn:
            cfg = _settings(conn)
            now = time.time()
            day, start, _ = _window(now)
            near = []
            for scope in (("", umo) if umo else ("",)):
                limit = cfg["overrides"].get(scope, cfg["per_umo"]) if scope else cfg["global"]
                if not any(limit.values()):
                    continue
                state = _current(conn, cfg, start, now, scope)["state"]
                if state == "paused":
                    return False
                if state == "near":
                    last = conn.execute("SELECT admitted FROM usage_cooldown WHERE day=? AND scope=?", (day, scope)).fetchone()
                    if last and 0 <= now - last[0] < cfg["cooldown_seconds"]:
                        return False
                    near.append(scope)
            for scope in near:
                conn.execute("INSERT OR REPLACE INTO usage_cooldown VALUES (?,?,?)", (day, scope, now))
            return True

    def report(self, umo: str = "") -> dict[str, Any]:
        umo = umo.strip()
        with self.store.usage_transaction() as conn:
            cfg = _settings(conn)
            now = time.time()
            day, start, end = _window(now)
            where, args = _WHERE, [start, now]
            if umo:
                where += " AND umo=?"
                args.append(umo)
            counts = dict(conn.execute("SELECT umo,COUNT(*) FROM usage_messages WHERE day=?" +
                                       (" AND umo=?" if umo else "") + " GROUP BY umo", (day, umo) if umo else (day,)))
            summary = dict(conn.execute("SELECT " + _AGG + where, args).fetchone())
            scope_sql = "CASE WHEN TRIM(COALESCE(umo,''))<>'' THEN 'session' WHEN usage_scope='public' THEN 'public' ELSE 'unknown' END"
            groups = {(r["umo"], r["scope"]): dict(r) for r in conn.execute(
                "SELECT COALESCE(umo,'') umo," + scope_sql + " scope," + _AGG + where + " GROUP BY COALESCE(umo,''),scope", args)}
            empty = dict(conn.execute("SELECT " + _AGG + " FROM token_usage_log WHERE 0").fetchone())
            for key in counts:
                groups.setdefault((key, "session"), {"umo": key, "scope": "session", **empty})
            for (key, _), row in groups.items():
                _messages(row, counts.get(key, 0))
                row["budget"] = _budget(cfg, row, key) if key else None
            keys = "provider_id,model,call_type,locality,background"
            models = [dict(r) for r in conn.execute(f"SELECT {keys},{_AGG}{where} GROUP BY {keys} ORDER BY total_tokens DESC", args)]
            for model in models:
                if model["background"] is not None:
                    model["background"] = bool(model["background"])
            budgets = {"global": _current(conn, cfg, start, now) if umo else _budget(cfg, summary),
                       "umo": _budget(cfg, summary, umo) if umo else None}
            return {"day": day, "start_at": start, "end_at": end, "umo": umo, "currency": "CNY",
                    "summary": _messages(summary, sum(counts.values())), "by_umo": list(groups.values()),
                    "by_model": models, "budgets": budgets, "settings": cfg}
