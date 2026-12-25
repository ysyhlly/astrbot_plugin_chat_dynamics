"""Sparse conditional pointer decoder, forward pass only. No training or external model.

A dynamic vocabulary consists of earlier messages, topic IDs, speakers and a null
symbol at each decoding step. V is the identity over message positions. The four
attention contexts are therefore distributions over the input positions.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from . import _kernel
from .encoding import PooledLexicon, lexical
from .lexicon import FLAGS, PAIRS
from .semantics import SENSE


def load_weights():
    return json.loads(Path(__file__).with_name("weights.json").read_text("utf8"))


def kernel_for(weights):
    """Static numeric kernel only for the exact, ordered matrices used to emit it."""
    signature = hashlib.sha256(json.dumps(weights, separators=(",", ":")).encode()).hexdigest()
    return _kernel if signature == _kernel.SIGNATURE else None


def validate(weights):
    """Reject broken manual edits at load time, before serving live messages."""
    if not isinstance(weights, dict) or weights.get("format") != "threadlm-sparse-pointer-v1":
        raise ValueError("不支持的权重版本")

    def number(x):
        return type(x) in (int, float) and -1e6 < x < 1e6 and math.isfinite(x)

    def mapping(row, section):
        if not isinstance(row, dict) or not all(number(x) for x in row.values()):
            raise ValueError(f"{section} 需要有限数值")

    heads = {"words", "answer", "contact", "recent"}
    slots = {"topic", "reply", "recipient"}
    for key in ("attention", "projections", "residual", "scales", "readout", "decoder", "ffn", "slot_weights"):
        if not isinstance(weights.get(key), dict):
            raise ValueError(f"缺失权重段 {key}")
        required = (
            heads
            if key in {"attention", "residual", "scales", "projections"}
            else slots
            if key in {"readout", "decoder"}
            else None
        )
        if required and set(weights[key]) != required:
            raise ValueError(f"{key} 缺少或多出投影名称")
    for k in ("attention", "ffn", "residual", "readout", "decoder"):
        for key, row in weights[k].items():
            mapping(row, k + "." + key)
    mapping(weights["scales"], "scales")
    mapping(weights["slot_weights"], "slot_weights")
    if "default" not in weights["slot_weights"] or any(not 0 <= v <= 3 for v in weights["scales"].values()):
        raise ValueError("缺少 slot_weights.default 或倍率超出范围")
    for name, row in weights["decoder"].items():
        if set(row) != {"temperature", "gap", "null"} or row["temperature"] < 1e-5 or row["gap"] < 0:
            raise ValueError(f"解码参数错误 {name}")
    tokens = set(FLAGS) | set(SENSE) | {prefix + k for prefix in ("q/", "a/") for k in PAIRS}
    for name, table in weights["projections"].items():
        if not isinstance(table, list):
            raise ValueError(f"投影必须按行提供 {name}")
        for row in table:
            if not (
                isinstance(row, (tuple, list))
                and len(row) == 3
                and all(isinstance(k, str) and k in tokens for k in row[:2])
                and number(row[2])
            ):
                raise ValueError(f"无效的投影行 {name}")


def dot(x, w):
    return sum(x.get(key, 0.0) * value for key, value in w.items())


def softmax(logits, temperature=1.0):
    top = max(logits)
    values = [math.exp((v - top) / temperature) for v in logits]
    z = sum(values)
    return [v / z for v in values]


def attention(x, w):
    """Sparse QK plus relative biases, one softmax per head over past + null slot."""
    for head, weights in w["attention"].items():
        distribution = softmax([dot(row, weights) for row in x] + [0.0])
        for row, a in zip(x, distribution, strict=False):
            row["h_" + head] = a * w["scales"][head]


def project(vectors, w, kernel=None):
    """Parallel ReLU layer and residual projections from evidence to pointer features."""
    if kernel is not None:
        scores = list(map(kernel.scores, vectors))
        for head, column in zip(w["attention"], zip(*scores, strict=True), strict=True):
            name = "h_" + head
            distribution = softmax((*column, 0.0))
            for v, value in zip(vectors, distribution, strict=False):
                v[name] = value
        for x in vectors:
            kernel.feedforward(x)
        return vectors
    attention(vectors, w)
    for x in vectors:
        hidden = {key: max(0.0, dot(x, row)) for key, row in w["ffn"].items()}
        x.update(hidden)
        x.update({key: dot(x, row) * w["scales"][key] for key, row in w["residual"].items()})
    return vectors


_KNOWN = frozenset(
    {
        "price",
        "date",
        "hour",
        "duration",
        "color",
        "count",
        "size",
        "transport",
        "drink",
        "platform",
        "device",
        "game",
        "language",
        "version",
        "temperature",
        "sweet",
        "distance",
        "capacity",
        "weight",
        "resolution",
        "voltage",
        "clothing",
    }
)

_LEXICAL = frozenset(("uni", "bi", "latin", "cos", "cover", "sense", "alias", "identical"))


def query_features(q, peer_count):
    f = q.flags
    v = {}
    v["unrelated_subject"] = "report_name" in q.tags
    v["second_hand"] = "report" in f
    v["one_peer"] = peer_count == 1
    v["several"] = peer_count > 1
    v["repeat"] = "repeat" in f
    v["subject"] = "question" in f and ("purchase" in f or "new" in f)
    v["length_short"] = len(q.raw) < 4
    v["second"] = "second" in f
    v["reply"] = "reply" in f
    v["q_question"] = "question" in f
    v["follow"] = "follow" in f
    v["vague"] = "vague" in f
    v["opening"] = "new" in f
    return v


def sparse_features(
    q,
    h,
    *,
    distance,
    age,
    to,
    same,
    incoming,
    returns,
    has_target,
    third,
    answered,
    continuing,
    was_mine,
    common,
    newest,
    exchanged,
):
    """Build the nonzero coordinates of a query-key product and positional bias."""
    v = lexical(q, h)
    f, g = q.flags, h.flags
    typed = h.ask & q.answer if h.ask and q.answer else ()
    qa = bool(typed)
    if qa and typed == {"fix"} and "feedback" in f:
        qa = False
    fix = "action" in g and "feedback" in f and "question" not in f
    mismatch = bool(has_target and not to)
    near = 1.0 / math.sqrt(distance)
    fresh = 1.0 / (1 + age / 90.0)
    # An open question can admit several value types. An answer with a strong
    # conflicting unit (a price vs. a time) should not complete that question.
    incompatible = bool(h.ask and not qa and not fix and not q.answer.isdisjoint(_KNOWN))
    agree = schedule = disagree = conflict = False
    for key, vals, temporal in q.active_facets:
        other = h.facets[key]
        if not other:
            continue
        if vals.isdisjoint(other):
            if temporal:
                disagree = True
            else:
                conflict = True
        elif temporal:
            schedule = True
        else:
            agree = True
    bridge = bool(
        ("price" in q.ask and "purchase" in g and ("follow_price" in f or len(q.raw) < 7))
        or ("hour" in q.ask and "arrival" in g)
        or (
            ("hour" in q.ask or "location" in q.ask or "transport" in q.ask)
            and "plan" in g
            and ("follow_plan" in f or v["sense"] > 0)
        )
        or ("platform" in q.ask and "platform" in h.answer)
        or ("device" in q.ask and "device" in h.answer)
        or ("breakage" in g and "advice" in f)
    )
    # Named residual-stream positions are fed into the hand-set ReLU matrices.
    # Keep distance and identity separate: two messages may have one author.
    v.update(common)
    v["other_issue"] = "fresh_issue" in q.tags and "fault_area" in h.tags and ("follow" not in f)
    v["one_reference"] = v["bi"] <= 1 and (not v["latin"]) and (v["uni"] <= 2)
    v["named_entity"] = bool(h.named) and any(n in q.raw for n in h.named)
    v["agrees"] = agree
    v["schedule"] = schedule
    v["time_disagrees"] = disagree
    v["conflicts"] = conflict
    v["called_new"] = "newpossession" in q.tags and "question" not in f and (not qa)
    v["bias"] = 1.0
    v["qa"] = qa
    v["alternative"] = len(typed) > 1
    v["fix"] = fix
    v["yn"] = "binary" in f and "open" in g
    v["incompatible"] = incompatible
    v["incoming"] = incoming
    v["returns"] = returns
    v["third"] = third
    v["self"] = same
    v["direct"] = to
    v["foreign"] = third and (not to) and (not incoming)
    v["continuing"] = continuing
    v["answered"] = answered
    v["was_mine"] = was_mine
    v["newest"] = newest
    v["past"] = distance > 4
    v["old"] = distance > 12 or age > 135
    v["rapid"] = distance <= 4 and age <= 75
    v["latest_exchange"] = exchanged
    v["bridge"] = bridge and ("question" not in g or ("plan" in g and "follow_plan" in f))
    v["new_item"] = "purchase" in f and "purchase" not in g and ("follow" not in f)
    v["named_code"] = (
        bool(q.ascii and h.ascii) and (not v["latin"]) and (not (q.ascii_number or h.ascii_number)) and (not qa)
    )
    v["shift_act"] = "question" in f and "purchase" in f and ("purchase" not in g) and ("follow" not in f)
    v["last"] = distance == 1
    v["near"] = near
    v["fresh"] = fresh
    v["stale"] = age > 180 or distance > 16
    v["mismatch"] = mismatch
    v["question"] = "question" in g
    v["common_ask"] = bool(q.ask & h.ask)
    v["choice_copied"] = "choice" in typed and bool(v["bi"])
    v["cancel_qa"] = same and (qa or fix)
    v["pooled"] = 0.0
    return v


def suppress_ties(rows, q):
    """Downweight recency when two direct calls have the same expected answer type."""
    competing = [v for v in rows if v["incoming"] and (v["qa"] or v["yn"] or v["fix"])]
    many = len(competing) > 1
    short = int(len(q.raw) < 7 and "question" not in q.flags)
    for row in rows:
        row["multiple_calls"] = int(many and row["incoming"] and not row["answered"])
        row["short_answer"] = short


def pool_topics(vectors, q, history, w, kernel=None):
    """A thread can be supported by phrases on different lines. Never add evidence by repetition."""
    groups = {}
    for i, turn in enumerate(history):
        groups.setdefault(turn.tid, []).append(i)
    if kernel is not None:
        score = kernel.lexical_score
    else:
        weights = {k: c for k, c in w["attention"]["words"].items() if k in _LEXICAL}

        def score(features):
            return dot(features, weights)

    for indices in groups.values():
        if len(indices) < 2:
            continue
        pooled = PooledLexicon.combine(history[i].enc for i in indices)
        whole = score(lexical(q, pooled))
        best = max(score(vectors[i]) for i in indices)
        extra = max(0.0, min(2.4, whole - best)) * w["scales"]["words"]
        for i in indices:
            vectors[i]["pooled"] = extra


def decode_step(slot, vectors, ids, weights, *, valid=None, trace=False, kernel=None, ranked=0):
    """Predict one symbol against a null logit and a runner-up-dependent abstain logit."""
    params = weights["decoder"][slot]
    out = weights["readout"][slot]
    best = {}
    compute = getattr(kernel, slot) if kernel is not None else None
    for i, (key, row) in enumerate(zip(ids, vectors, strict=True)):
        if not key or (valid is not None and not valid[i]):
            continue
        if compute is not None:
            logit = compute(row)
        elif "_base" in row:
            logit = row["_base"][slot] + sum(
                row.get(key, 0.0) * out.get(key, 0.0)
                for key in ("same_topic", "other_topic", "same_parent", "other_parent")
            )
        else:
            logit = dot(row, out)
        if slot == "topic" and "topic_bonus" in row:
            logit += row["topic_bonus"]
        if key not in best or logit > best[key][0]:
            best[key] = (logit, i)
    if not trace and not ranked:
        # Argmax needs only the top two distinct IDs, no normalization or sorting.
        first = second = -math.inf
        winner = None
        index = -1
        for name, (score, pos) in best.items():
            if score > first:
                first, second, winner, index = score, first, name, pos
            elif score > second:
                second = score
        if first > max(params["null"], second + params["gap"]):
            return winner, index, []
        return None, -1, []
    order = sorted(best.items(), key=lambda item: -item[1][0])
    null = params["null"]
    if len(order) > 1:
        null = max(null, order[1][1][0] + params["gap"])
    if not trace:
        audit = [{"id": name, "score": round(z, 4)} for name, (z, _) in order[:ranked]]
        if order and order[0][1][0] > null:
            return order[0][0], order[0][1][1], audit
        return None, -1, audit
    # The null token wins ties. Probabilities describe this model, not measured accuracy.
    choices = [(None, (null, -1)), *order]
    choices.sort(key=lambda item: -item[1][0])
    mass = softmax([value[0] for _, value in choices], params["temperature"])
    key, (_, i) = choices[0]
    audit = []
    if trace:
        audit = [
            {"id": name, "score": round(z, 4), "mass": round(p, 5)}
            for (name, (z, _)), p in zip(choices, mass, strict=True)
        ]
    return key, i, audit


def decode(
    w,
    vectors,
    history,
    uid,
    *,
    mask_topic=False,
    mask_reply=False,
    address=(),
    trace=False,
    kernel=None,
    ranked=0,
):
    """Autoregressive factorization p(T|X) p(R|T,X) p(U|R,T,X)."""
    tids = [h.tid for h in history]
    mids = [h.msg.mid for h in history]
    uids = [h.msg.uid for h in history]
    audit = {}
    valid = [not mask_topic] * len(history)
    tid, ti, audit["topic"] = decode_step(
        "topic", vectors, tids, w, valid=valid, trace=trace, kernel=kernel, ranked=ranked
    )
    for row, t in zip(vectors, tids, strict=True):
        row["same_topic"] = int(tid is not None and t == tid)
        row["other_topic"] = int(tid is not None and t != tid)

    valid = [
        not mask_reply and user != uid and tid is not None and t == tid and (not address or user in address)
        for t, user in zip(tids, uids, strict=True)
    ]
    mid, ri, audit["reply"] = decode_step(
        "reply", vectors, mids, w, valid=valid, trace=trace, kernel=kernel, ranked=ranked
    )
    for row, msg in zip(vectors, mids, strict=True):
        row["same_parent"] = int(mid is not None and msg == mid)
        row["other_parent"] = int(mid is not None and msg != mid)
    valid = [
        u != uid and (tid is None or tid == t) and (mid is None or mid == m)
        for u, t, m in zip(uids, tids, mids, strict=True)
    ]
    target, ui, audit["recipient"] = decode_step(
        "recipient", vectors, uids, w, valid=valid, trace=trace, kernel=kernel, ranked=ranked
    )
    return tid, mid, target, (ti, ri, ui), audit
