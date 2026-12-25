"""Core DB v4 DDL for the autonomy loop (cycles, outcomes, quota, runtime)."""

from __future__ import annotations

AUTONOMY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_cycles (
    cycle_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL NOT NULL DEFAULT 0,
    trigger TEXT NOT NULL DEFAULT 'scheduled',
    mode TEXT NOT NULL DEFAULT 'off',
    state_json TEXT NOT NULL DEFAULT '{}',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    action TEXT NOT NULL DEFAULT 'stay',
    intent_id TEXT NOT NULL DEFAULT '',
    umo TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    decision_json TEXT NOT NULL DEFAULT '{}',
    draft_text TEXT NOT NULL DEFAULT '',
    llm_calls INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0,
    label TEXT NOT NULL DEFAULT '',
    label_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_autonomy_cycles_persona ON autonomy_cycles(persona_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_autonomy_cycles_action ON autonomy_cycles(action, created_at DESC);

CREATE TABLE IF NOT EXISTS autonomy_outcomes (
    cycle_id TEXT PRIMARY KEY,
    umo TEXT NOT NULL,
    intent_id TEXT NOT NULL DEFAULT '',
    sent_at REAL NOT NULL,
    window_ends_at REAL NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'pending',
    outcome_at REAL NOT NULL DEFAULT 0,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_autonomy_outcomes_umo ON autonomy_outcomes(umo, outcome, window_ends_at);
CREATE INDEX IF NOT EXISTS idx_autonomy_outcomes_window ON autonomy_outcomes(outcome, window_ends_at);

CREATE TABLE IF NOT EXISTS autonomy_quota (
    umo TEXT NOT NULL,
    day TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    ignore_streak INTEGER NOT NULL DEFAULT 0,
    last_attempt_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (umo, day)
);

CREATE TABLE IF NOT EXISTS autonomy_runtime (
    persona_id TEXT PRIMARY KEY,
    next_due_at REAL NOT NULL DEFAULT 0,
    last_cycle_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
"""

AUTONOMY_PROFILE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_group_profile (
    umo TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
"""
