"""Level climb: placement that starts low and goes up (the transition logic only).

A branch is one ladder of prerequisite ideas. Levels run from 1 (the most basic idea, "Noob") up to the cap,
topic level + 1, and may be fractional. ``start`` builds the state, ``transition`` applies one event and returns a
new state, ``outcome`` reports each branch. Pure functions over plain dicts: no model, no database, inputs are never
mutated, and an invalid event raises ``ValueError``.

Events:
- ``{"kind": "next", "branch": id}``: issue the branch's next placement question, or end the branch.
- ``{"kind": "answer", "id": qid, "correct": True | False | None, "confidence": float | None}``: ``None`` is
  "I don't know" and counts as a miss.
- ``{"kind": "hint" | "guidance" | "retry", "id": missed qid, "correct": bool}`` (a hint has no correctness): the
  guided sub-thread after a miss. It only sets the gap depth of the missed idea.
"""

from __future__ import annotations

import copy
import math

from . import progress

LIMIT = 12      # placement questions in the whole climb; hints, guidance and retries do not count
TRUST = 0.5     # a right answer is trusted only above this confidence ("Coin flip" holds)
CLOSED = 0.25   # the halving search ends when HI - LO is this or less


def _num(x, lo: float, hi: float, what: str) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not lo <= x <= hi:
        raise ValueError(f"invalid {what}: {x!r}")
    return float(x)


def _same_level(a: float, b: float) -> bool:
    """Equal up to float rounding (1.2 and 2.2 halve to 1.7000000000000002), never a genuinely nearby level."""
    return math.isclose(a, b, rel_tol=0, abs_tol=4 * max(math.ulp(a), math.ulp(b)))


def _id(x) -> str:
    if not isinstance(x, str) or not x:
        raise ValueError(f"invalid id: {x!r}")
    return x


def start(topic_level: float, branches: dict[str, float]) -> dict:
    """A new climb; ``branches`` maps each branch id to its start level within [1, cap]."""
    cap = _num(topic_level, 1, math.inf, "topic level") + 1
    if not isinstance(branches, dict) or not branches:
        raise ValueError("a climb needs at least one branch")
    out = {}
    for bid, lv in branches.items():
        lv = _num(lv, 1, cap, "start level")
        out[_id(bid)] = {"level": lv, "request": lv, "lo": None, "hi": None, "floor_misses": [], "evidence": {},
                         "depth": {}, "guide": None, "status": "active", "reason": None, "result": None}
    return {"cap": cap, "count": 0, "used": [], "pending": None, "seen": {}, "branches": out}


def _bank(state: dict, bank: list[dict]) -> dict[str, dict]:
    """The validated bank by question id. An id already asked must keep the metadata it was asked with."""
    if not isinstance(bank, list):
        raise ValueError("the bank must be a list")
    out = {}
    for q in bank:
        if not isinstance(q, dict):
            raise ValueError(f"invalid question: {q!r}")
        qid, n = _id(q.get("id")), q.get("option_count")
        if qid in out:
            raise ValueError(f"duplicate question id: {qid!r}")
        if isinstance(n, bool) or not isinstance(n, int) or not 2 <= n <= 5:
            raise ValueError(f"invalid option count: {n!r}")
        meta = {"branch_id": _id(q.get("branch_id")), "idea_id": _id(q.get("idea_id")),
                "level": _num(q.get("level"), 1, state["cap"], "level"), "option_count": n}
        if meta["branch_id"] not in state["branches"]:
            raise ValueError(f"unknown branch: {meta['branch_id']!r}")
        if state["seen"].get(qid, meta) != meta:
            raise ValueError(f"question {qid!r} changed after it was asked")
        out[qid] = meta
    return out


def transition(state: dict, event: dict, bank: list[dict]) -> dict:
    """The state after ``event``; ``bank`` holds the questions the climb may ask."""
    s = copy.deepcopy(state)
    qs = _bank(s, bank)
    kind = event.get("kind") if isinstance(event, dict) else None
    if kind == "next":
        _next(s, event, qs)
    elif kind == "answer":
        _answer(s, event)
    elif kind in ("hint", "guidance", "retry"):
        _guide(s, event)
    else:
        raise ValueError(f"invalid event: {event!r}")
    return s


def _end(b: dict, reason: str, result: float | None) -> None:
    b["status"], b["reason"], b["result"] = "done", reason, result


def _next(s: dict, event: dict, qs: dict[str, dict]) -> None:
    bid = _id(event.get("branch"))
    b = s["branches"].get(bid)
    if b is None or b["status"] != "active":
        raise ValueError(f"no active branch {bid!r}")
    if s["pending"] is not None:
        raise ValueError("a placement question is still unanswered")
    floor = b["floor_misses"] if b["request"] == 1 else []  # R6: another basic idea after a miss at level 1
    free = sorted(i for i, q in qs.items() if i not in s["used"] and q["branch_id"] == bid
                  and _same_level(q["level"], b["request"]) and q["idea_id"] not in floor)
    if not free:  # partial: never a nearby level, never Noob
        _end(b, "exhausted", b["lo"])
        return
    qid = free[0]
    s["seen"][qid], s["pending"], b["guide"] = qs[qid], qid, None
    s["used"].append(qid)
    s["count"] += 1


def _answer(s: dict, event: dict) -> None:
    qid = s["pending"]
    if qid is None or event.get("id") != qid:
        raise ValueError("this is not the unanswered question")
    correct, conf = event.get("correct", ""), event.get("confidence")
    if not (correct is None or isinstance(correct, bool)):
        raise ValueError(f"invalid correctness: {correct!r}")
    if conf is not None:
        _num(conf, 0, 1, "confidence")
    q = s["seen"][qid]
    b, n, idea = s["branches"][q["branch_id"]], q["level"], q["idea_id"]
    s["pending"], b["level"] = None, n
    if not correct:  # a miss; None is "I don't know"
        b["evidence"][idea], b["depth"][idea] = "gap", "small"
        b["guide"] = {"id": qid, "wrong": False, "retried": False}
        b["hi"] = n if b["hi"] is None else min(b["hi"], n)
        if b["lo"] is not None:
            b["request"] = (b["lo"] + n) / 2  # R5a: halve between the trusted level and the miss
        else:
            b["request"] = max(1.0, n - 1)  # R5b: a whole level down, so repeated misses reach Noob
            if n == 1:
                if idea not in b["floor_misses"]:
                    b["floor_misses"].append(idea)
                if len(b["floor_misses"]) >= 2:
                    _end(b, "noob", 1.0)
    elif conf is None or conf <= TRUST or progress.guessed(True, conf, q["option_count"]):
        b["evidence"][idea] = "uncertain"  # R4: a guess holds the level; the next question is asked there
    else:
        b["evidence"][idea] = "known"
        b["lo"] = n if b["lo"] is None else max(b["lo"], n)
        b["request"] = min(n + 1, s["cap"])
        if n >= s["cap"]:
            _end(b, "cap_reached", n)
    lo, hi = b["lo"], b["hi"]
    if b["status"] == "active" and lo is not None and hi is not None \
            and (hi - lo <= CLOSED or not lo < b["request"] < hi):
        _end(b, "bracket_closed", lo)  # R5c
    if s["count"] >= LIMIT:  # R8: the last question is answered; a 13th is never issued
        for o in s["branches"].values():
            if o["status"] == "active":
                _end(o, "question_limit", o["lo"])


def _guide(s: dict, event: dict) -> None:
    """R7: guidance after a miss only sets the missed idea's gap depth."""
    qid = event.get("id")
    b = next((b for b in s["branches"].values() if b["guide"] and b["guide"]["id"] == qid), None)
    if b is None or b["guide"]["retried"]:
        raise ValueError(f"no open guidance for {qid!r}")
    g, kind, correct = b["guide"], event["kind"], event.get("correct")
    if kind == "hint":
        return
    if not isinstance(correct, bool):
        raise ValueError(f"invalid correctness: {correct!r}")
    if kind == "guidance":
        g["wrong"] = g["wrong"] or not correct
        return
    g["retried"] = True
    b["depth"][s["seen"][qid]["idea_id"]] = "deep" if not correct else "medium" if g["wrong"] else "small"


def outcome(state: dict, bank: list[dict]) -> dict[str, dict]:
    """Each branch's result. Known, uncertain, gap and untested ideas stay apart; untested are the bank's ideas of
    the branch with no placement evidence."""
    qs = _bank(state, bank)
    out = {}
    for bid, b in state["branches"].items():
        ev = b["evidence"]
        ideas = {q["idea_id"] for q in qs.values() if q["branch_id"] == bid}
        out[bid] = {"status": b["status"], "reason": b["reason"], "level": b["result"],
                    "known": sorted(i for i in ev if ev[i] == "known"),
                    "uncertain": sorted(i for i in ev if ev[i] == "uncertain"),
                    "gaps": {i: b["depth"][i] for i in sorted(ev) if ev[i] == "gap"},
                    "untested": sorted(ideas - ev.keys())}
    return out
