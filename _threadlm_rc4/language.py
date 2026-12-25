"""Factorized Q/K projections over utterance tokens, including an open-vocabulary channel.

Every row (query token, prior token, value) expands to one latent coordinate.
For row j=(a,b,c), Wq[a,j]=c and Wk[b,j]=1. The attention logit is
(E_current Wq) (E_history Wk)^T plus a relative-position / evidence bias.
V copies the local message position, never a memorized account ID.
"""

from __future__ import annotations

from .lexicon import PAIRS


def projections(weights):
    table = {name: list(rows) for name, rows in weights["projections"].items()}
    for kind in PAIRS:
        scale = weights["slot_weights"].get(kind, weights["slot_weights"]["default"])
        table["answer"].append(("a/" + kind, "q/" + kind, scale))
    return table


def token_set(enc):
    return enc.tokens


def make_query(enc, tables):
    query = token_set(enc)
    return {head: [(k, v) for q, k, v in rows if q in query] for head, rows in tables.items()}


def add_projections(vectors, q, history, tables):
    """CPU implementation of the sparse matrix products. A different token basis for each head."""
    for name, active in make_query(q, tables).items():
        key = "qk_" + name
        if not active:
            for v in vectors:
                v[key] = 0
        elif len(active) == 1:
            k, score = active[0]
            for v, p in zip(vectors, history, strict=True):
                v[key] = score if k in p.enc.tokens else 0
        else:
            for v, p in zip(vectors, history, strict=True):
                tokens = p.enc.tokens
                v[key] = sum(score for k, score in active if k in tokens)
