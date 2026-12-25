"""Optional labels for human review. No raw prompts or message content."""

from typing import Any

# Numerical features only. Stored separately so samples survive rotation of the 2,000-row replay buffer.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_reviews (
    decision_id INTEGER PRIMARY KEY,
    umo TEXT NOT NULL,
    topic TEXT NOT NULL,
    recipient TEXT NOT NULL,
    expected_ref TEXT NOT NULL DEFAULT '',
    features_json TEXT NOT NULL,
    reviewed_at REAL NOT NULL,
    revision INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS graph_reviews_scope ON graph_reviews(umo, reviewed_at DESC);
"""


def ensure_schema(conn: Any) -> None:
    conn.executescript(_SCHEMA)
