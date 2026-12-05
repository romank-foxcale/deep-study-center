"""What the learner knows per idea: saved ladders, knowledge events and the profile replayed from them (SPEC §56).

- **Ladders** (from the level climb's generator) are immutable versions: the same topic, topic level, cap and rungs
  give the same id; any change makes a new version. A rung is a graph node (the idea's identity); its level belongs
  to the ladder, so the same idea can sit at different levels on different ladders.
- **Knowledge events** are append-only: one row per thing learned about an idea. A wrong one is voided, never edited.
- **The profile** is one row per node, replayed from the node's non-voided events oldest first (``_replay``). A row is
  rewritten only when the fingerprint of its events changed.
- **Provenance**: ``source_ref`` names the evidence behind an event, ``parent_ref`` (optional) the record that owns
  it. Canonical refs are ``answer:<evidence.id>``, ``grading:<gradings.id>``, ``session_answer:<session_items.id>``,
  ``session:<id>``, ``bookstudy:<id>``, ``goal:<id>``, ``lesson:<concept id>`` and ``climb:<unique id>``; older opaque
  source refs stay valid. When the evidence or owner goes, ``void`` voids the events whose ``source_ref`` or
  ``parent_ref`` equals its ref (exact match, never a pattern), in the caller's transaction.

Pure functions over the database: no model calls. Nothing in sessions, the API or the UI uses this yet.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timezone

from . import engine, graph
from .climb import _id, _num
from .db import DB, dumps, now

STATES = ("known", "uncertain", "gap", "untested")
DEPTHS = ("deep", "medium", "small")
SOURCES = ("climb", "lesson_check", "explain_back", "practice", "legacy")
INDEPENDENT = ("climb", "lesson_check", "explain_back", "practice")  # evidence that can clear a gap (not legacy)
BACKFILLED = "knowledge_backfill"  # meta key: the one-time legacy import ran (db.py, seed.py)
REFS = ("answer", "grading", "session_answer", "session", "bookstudy", "goal", "lesson", "climb")  # "<kind>:<id>"
REFRESH_DAYS = 60  # support older than this starts the climb one level lower (a refresher)
_COLS = ("ts", "node_id", "ladder_id", "level", "state", "gap_depth", "confidence", "source", "source_ref", "parent_ref")


def _hash(v) -> str:
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _utc(ts) -> str:
    """An ISO timestamp in UTC (no offset: already UTC)."""
    try:
        return engine._ts(ts).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        raise ValueError(f"invalid timestamp: {ts!r}") from None


def _order(e: dict):
    return engine._ts(e["ts"]), e["id"]


# ---------------------------------------------------------------- ladders

def save_ladder(db: DB, ladder: dict) -> str:
    """Save a ladder ``{topic, topic_level, cap, rungs: [{id, title, statement, level, branch, prereqs}]}`` and return
    its id. The same ladder again (rungs and prerequisites in any order, 3 or 3.0) returns the existing version."""
    if not isinstance(ladder, dict):
        raise ValueError(f"invalid ladder: {ladder!r}")
    topic = _id(ladder.get("topic"))
    level = _num(ladder.get("topic_level"), 1, math.inf, "topic level")
    cap = _num(ladder.get("cap"), 1, math.inf, "cap")
    if cap != level + 1:
        raise ValueError(f"the cap must be the topic level + 1: {cap!r}")
    rungs = ladder.get("rungs")
    if not isinstance(rungs, list) or not rungs:
        raise ValueError("a ladder needs at least one rung")
    canon: dict[str, dict] = {}
    for r in rungs:
        if not isinstance(r, dict):
            raise ValueError(f"invalid rung: {r!r}")
        rid, pre, says = _id(r.get("id")), r.get("prereqs"), r.get("statement")
        if rid in canon:
            raise ValueError(f"duplicate rung: {rid!r}")
        if not isinstance(pre, list) or not isinstance(says, str):
            raise ValueError(f"invalid rung: {r!r}")
        canon[rid] = {"id": rid, "title": _id(r.get("title")), "statement": says,
                      "level": _num(r.get("level"), 1, cap, "level"), "branch": _id(r.get("branch")),
                      "prereqs": sorted({_id(p) for p in pre})}
    for r in canon.values():
        bad = [p for p in r["prereqs"] if p not in canon or p == r["id"]]
        if bad:
            raise ValueError(f"invalid prerequisites of {r['id']!r}: {bad!r}")
    rows = [canon[k] for k in sorted(canon)]
    fp = _hash(rows)
    lid = "ladder-" + _hash([topic, level, cap, fp])[:16]
    with graph._writing(db):
        if db.one("SELECT 1 FROM ladders WHERE id=?", (lid,)):
            return lid
        graph.sync(db)  # a concept's id is its node: reuse it, do not make a second node
        ts = now()
        db.conn.execute("INSERT INTO ladders(id, topic, topic_level, cap, created_at, fingerprint) VALUES(?,?,?,?,?,?)",
                        (lid, topic, level, cap, ts, fp))
        for r in rows:
            db.conn.execute("INSERT OR IGNORE INTO nodes(id, title, statement, kind, created_at, origin) VALUES(?,?,?,?,?,?)",
                            (r["id"], r["title"], r["statement"], "concept", ts, "climb"))
            if db.conn.execute("SELECT changes()").fetchone()[0]:
                db.conn.execute("INSERT INTO node_fts(node_id, text) VALUES(?,?)", (r["id"], f'{r["title"]} {r["statement"]}'))
            db.conn.execute("""INSERT INTO ladder_rungs(ladder_id, node_id, level, branch, prereqs, title, statement)
                               VALUES(?,?,?,?,?,?,?)""",
                            (lid, r["id"], r["level"], r["branch"], dumps(r["prereqs"]), r["title"], r["statement"]))
    return lid


# ---------------------------------------------------------------- events

def _event(db: DB, node_id, state, source, source_ref, ladder_id, level, gap_depth, confidence, ts,
           parent_ref=None) -> dict:
    """A validated event row (not written). On a ladder, the level is the idea's level there, never another one."""
    if parent_ref is not None:
        kind, _, rest = _id(parent_ref).partition(":")
        if kind not in REFS or not rest:
            raise ValueError(f"invalid parent ref: {parent_ref!r}")
    if state not in STATES:
        raise ValueError(f"invalid state: {state!r}")
    if source not in SOURCES:
        raise ValueError(f"invalid source: {source!r}")
    if (state == "gap") != (gap_depth is not None) or (gap_depth is not None and gap_depth not in DEPTHS):
        raise ValueError(f"invalid gap depth for {state!r}: {gap_depth!r}")
    if confidence is not None:
        confidence = _num(confidence, 0, 1, "confidence")
    if source == "climb" and ladder_id is None:
        raise ValueError("climb evidence needs its ladder")
    if source == "legacy" and (state != "known" or ladder_id is not None):
        raise ValueError("legacy evidence is known, without a ladder")
    _id(node_id)
    if ladder_id is None:
        if level is not None:
            raise ValueError("a level belongs to a ladder")
        if not db.one("SELECT 1 FROM nodes WHERE id=?", (node_id,)):
            raise ValueError(f"unknown idea: {node_id!r}")
    else:
        rung = db.one("SELECT level FROM ladder_rungs WHERE ladder_id=? AND node_id=?", (ladder_id, node_id))
        if not rung:
            raise ValueError(f"{node_id!r} is not on ladder {ladder_id!r}")
        if level is not None and _num(level, 1, math.inf, "level") != rung["level"]:
            raise ValueError(f"{node_id!r} is at level {rung['level']} on this ladder, not {level!r}")
        level = rung["level"]
    return {"ts": now() if ts is None else _utc(ts), "node_id": node_id, "ladder_id": ladder_id, "level": level,
            "state": state, "gap_depth": gap_depth, "confidence": confidence, "source": source,
            "source_ref": _id(source_ref), "parent_ref": parent_ref}


def _insert(db: DB, ev: dict) -> dict:
    eid = db.conn.execute(f"INSERT INTO knowledge_events({', '.join(_COLS)}) VALUES({', '.join('?' * len(_COLS))})",
                          [ev[c] for c in _COLS]).lastrowid
    return db.one("SELECT * FROM knowledge_events WHERE id=?", (eid,))


def record(db: DB, node_id: str, state: str, source: str, source_ref: str, *, ladder_id: str | None = None,
           level: float | None = None, gap_depth: str | None = None, confidence: float | None = None,
           ts: str | None = None, independent: bool = True, parent_ref: str | None = None) -> dict | None:
    """Append one thing learned about an idea and refresh its profile row. ``independent=False`` (a guided retry, a
    hint, feedback) is no evidence: nothing is written and nothing is refreshed. ``parent_ref``: the owner (``REFS``)."""
    with graph._writing(db):
        ev = _event(db, node_id, state, source, source_ref, ladder_id, level, gap_depth, confidence, ts, parent_ref)
        if not independent:
            return None
        out = _insert(db, ev)
        if parent_ref:
            db.conn.execute("UPDATE knowledge_events SET parent_ref=? WHERE id=?", (parent_ref, out["id"]))
            out["parent_ref"] = parent_ref
        rebuild(db, [node_id])
    return out


def record_climb(db: DB, ladder_id: str, climb_state: dict, source_ref: str, *,
                 parent_ref: str | None = None) -> list[dict]:
    """One climb event per idea the climb tested (known, uncertain, or gap with its depth), at the idea's level on this
    ladder, never the level the question was asked at. Untested ideas, branch levels and stop reasons write nothing.
    The whole state is checked before anything is written. The same ``source_ref`` again returns what it wrote first.
    A climb that must go with its goal, lesson or session names that owner in ``parent_ref``."""
    _id(source_ref)
    with graph._writing(db):
        rungs = {r["node_id"]: r["branch"] for r in db.q("SELECT node_id, branch FROM ladder_rungs WHERE ladder_id=?",
                                                         (ladder_id,))}
        if not rungs:
            raise ValueError(f"unknown ladder: {ladder_id!r}")
        branches = climb_state.get("branches") if isinstance(climb_state, dict) else None
        if not isinstance(branches, dict):
            raise ValueError("invalid climb state")
        ts, todo = now(), []
        for bid in sorted(branches):
            b = branches[bid]
            ev, depth = (b.get("evidence"), b.get("depth")) if isinstance(b, dict) else (None, None)
            if not isinstance(ev, dict) or not isinstance(depth, dict):
                raise ValueError(f"invalid climb branch: {bid!r}")
            for idea in sorted(ev):
                if rungs.get(idea) != bid:
                    raise ValueError(f"{idea!r} is not on branch {bid!r} of ladder {ladder_id!r}")
                if ev[idea] not in ("known", "uncertain", "gap"):
                    raise ValueError(f"invalid climb evidence: {ev[idea]!r}")
                todo.append(_event(db, idea, ev[idea], "climb", source_ref, ladder_id, None,
                                   depth.get(idea) if ev[idea] == "gap" else None, None, ts, parent_ref))
        out = []
        for e in todo:
            old = db.one("""SELECT * FROM knowledge_events WHERE source='climb' AND source_ref=? AND ladder_id=?
                            AND node_id=?""", (e["source_ref"], ladder_id, e["node_id"]))
            out.append(old or _insert(db, e))
        rebuild(db, [e["node_id"] for e in todo])
    return out


def void(db: DB, source_refs: list[str]) -> list[str]:
    """The evidence or owner behind these refs went away: void the active events whose ``source_ref`` or
    ``parent_ref`` equals one of them (rows stay, history keeps them) and rebuild those ideas' profile rows, inside the
    caller's transaction. Returns the affected node ids, sorted; nothing matched writes nothing."""
    refs = sorted(set(source_refs))
    if not refs:
        return []
    # lean: one IN list per call (SQLite allows 32766 variables) and a table scan; chunk the refs or index
    # source_ref/parent_ref if one owner ever holds that many records or the log grows large.
    marks = ",".join("?" * len(refs))
    where = f"voided=0 AND (source_ref IN ({marks}) OR parent_ref IN ({marks}))"
    with graph._writing(db):
        nodes = sorted({r["node_id"] for r in db.q(f"SELECT node_id FROM knowledge_events WHERE {where}", refs * 2)})
        if nodes:
            db.conn.execute(f"UPDATE knowledge_events SET voided=1 WHERE {where}", refs * 2)
            rebuild(db, nodes)
    return nodes


# ---------------------------------------------------------------- the profile

def _replay(events: list[dict]) -> dict:
    """The profile of one node from its non-voided events, oldest first. The newest event wins, except: a gap holds
    until a newer known from an independent source (not legacy); uncertain only replaces untested. ``cur`` is the
    event that set the state: its date, source and confidence support it."""
    cur = best = None
    for e in events:
        now_state = cur["state"] if cur else "untested"
        if now_state == "gap":
            take = e["state"] == "gap" or (e["state"] == "known" and e["source"] in INDEPENDENT)
        else:
            take = e["state"] != "uncertain" or now_state == "untested"
        if take:
            cur = e
        if e["state"] == "known" and e["level"] is not None and (best is None or e["level"] >= best["level"]):
            best = e  # the highest known level ever, with its own ladder (a tie: the later event)
    return {"state": cur["state"], "gap_depth": cur["gap_depth"], "best_level": best and best["level"],
            "best_ladder_id": best and best["ladder_id"], "supported_at": cur["ts"], "source": cur["source"],
            "confidence": cur["confidence"]}


def rebuild(db: DB, node_ids: list[str] | None = None) -> None:
    """Replay the profile rows of these nodes (None: every node with events or a row) whose events changed since the
    row was written; a node with no active events left loses its row. ``[]`` does nothing."""
    if node_ids is not None and not node_ids:
        return
    with graph._writing(db):
        if node_ids is None:
            nodes = {r["node_id"] for r in db.q("SELECT node_id FROM knowledge_events UNION SELECT node_id FROM knowledge_profile")}
            where, args = "", []
        else:
            nodes = set(node_ids)
            where, args = f" AND node_id IN ({','.join('?' * len(nodes))})", sorted(nodes)
        events: dict[str, list[dict]] = {}
        # lean: replays every active event of the selected nodes to compare fingerprints; keep a per-node event
        # counter or hash column if the log grows past what one scan reads quickly.
        for e in db.q(f"SELECT * FROM knowledge_events WHERE voided=0{where}", args):
            events.setdefault(e["node_id"], []).append(e)
        have = {r["node_id"]: r["fingerprint"] for r in db.q(f"SELECT node_id, fingerprint FROM knowledge_profile WHERE 1{where}", args)}
        for nid in sorted(nodes):
            evs = sorted(events.get(nid, []), key=_order)
            if not evs:
                if nid in have:
                    db.conn.execute("DELETE FROM knowledge_profile WHERE node_id=?", (nid,))
                continue
            fp = _hash([[e["id"], *(e[c] for c in _COLS)] for e in evs])
            if have.get(nid) == fp:
                continue
            row = dict(_replay(evs), fingerprint=fp)
            if nid in have:
                db.conn.execute(f"UPDATE knowledge_profile SET {', '.join(f'{k}=?' for k in row)} WHERE node_id=?",
                                [*row.values(), nid])
            else:
                db.conn.execute(f"INSERT INTO knowledge_profile(node_id, {', '.join(row)}) VALUES({', '.join('?' * (len(row) + 1))})",
                                [nid, *row.values()])


def profile(db: DB, node_ids: list[str] | None = None) -> list[dict]:
    """The current profile rows of these nodes (None: all), refreshed first."""
    if node_ids is not None and not node_ids:
        return []
    with graph._writing(db):
        rebuild(db, node_ids)
        if node_ids is None:
            return db.q("SELECT * FROM knowledge_profile ORDER BY node_id")
        ids = sorted(set(node_ids))
        return db.q(f"SELECT * FROM knowledge_profile WHERE node_id IN ({','.join('?' * len(ids))}) ORDER BY node_id", ids)


def history(db: DB, node_id: str) -> list[dict]:
    """Every event of one idea, voided ones too, oldest first (the progress log and level chart read this)."""
    return sorted(db.q("SELECT * FROM knowledge_events WHERE node_id=?", (node_id,)), key=_order)


def level_on(db: DB, ladder_id: str) -> dict[str, float | None]:
    """Per branch of this saved ladder, the highest level of an idea the learner knows now, read from this ladder's
    rungs (None: nothing known on the branch). A level from another ladder is never used."""
    rungs = db.q("SELECT node_id, level, branch FROM ladder_rungs WHERE ladder_id=?", (ladder_id,))
    if not rungs:
        raise ValueError(f"unknown ladder: {ladder_id!r}")
    known = {p["node_id"] for p in profile(db, [r["node_id"] for r in rungs]) if p["state"] == "known"}
    out: dict[str, float | None] = {}
    for r in rungs:
        cur = out.setdefault(r["branch"], None)
        if r["node_id"] in known and (cur is None or r["level"] > cur):
            out[r["branch"]] = r["level"]
    return out


def start_levels(db: DB, ladder_id: str, today: date | None = None) -> dict[str, float]:
    """Per branch, the level a new climb on this ladder starts at (``climb.start``): the highest level known now on
    this ladder (``level_on``), 1 lower when the support of that idea (``supported_at``; the newest among equal
    rungs) is more than ``REFRESH_DAYS`` UTC calendar days before ``today`` (default: today in UTC). Never below 1;
    fractions stay; nothing known on a branch starts at 1."""
    today = today or datetime.now(timezone.utc).date()
    with graph._writing(db):
        levels = level_on(db, ladder_id)
        rungs = db.q("SELECT node_id, level, branch FROM ladder_rungs WHERE ladder_id=?", (ladder_id,))
        support = {p["node_id"]: p["supported_at"] for p in profile(db, [r["node_id"] for r in rungs])
                   if p["state"] == "known"}
    out: dict[str, float] = {}
    for branch, level in levels.items():
        if level is None:
            out[branch] = 1.0
            continue
        ts = max((engine._ts(support[r["node_id"]]) for r in rungs
                  if r["branch"] == branch and r["level"] == level and r["node_id"] in support))
        old = (today - ts.astimezone(timezone.utc).date()).days > REFRESH_DAYS
        out[branch] = max(1.0, level - 1) if old else level
    return out


def timeline(db: DB, ladder_id: str) -> dict[str, list[tuple[str, float]]]:
    """Per branch of this saved ladder, the dated points (event time, rung level) of the non-voided climb and lesson
    check events on this ladder, oldest first (UTC time, then id): the level chart. Read from the events (``history``),
    never from the profile; a branch without points has an empty list."""
    rungs = db.q("SELECT node_id, branch FROM ladder_rungs WHERE ladder_id=?", (ladder_id,))
    if not rungs:
        raise ValueError(f"unknown ladder: {ladder_id!r}")
    out: dict[str, list[tuple[str, float]]] = {r["branch"]: [] for r in rungs}
    points = sorted(((r["branch"], e) for r in rungs for e in history(db, r["node_id"])
                     if not e["voided"] and e["ladder_id"] == ladder_id and e["source"] in ("climb", "lesson_check")),
                    key=lambda p: _order(p[1]))
    for branch, e in points:
        out[branch].append((e["ts"], e["level"]))
    return out


# ---------------------------------------------------------------- legacy

def backfill_legacy(db: DB) -> list[dict]:
    """Once, when the tables are new (db.py): a known event, source "legacy", for every idea the app already counts as
    learned (``graph.states``), dated by the newest non-voided passing evidence behind that state. No ladder, level,
    confidence or gap comes from old data. A node that already has a legacy event (even voided) is skipped."""
    from . import plan_nodes
    with graph._writing(db):
        st = graph.states(db)
        nodes = graph.node_of(db)
        all_nodes = {r["id"] for r in db.q("SELECT id FROM nodes")}
        item_node = plan_nodes.item_nodes(db)
        support: dict[str, list[str]] = {}
        for r in db.q("SELECT concept_id, item_id, ts, score, correct FROM evidence WHERE voided=0"):
            if (r["score"] if r["score"] is not None else float(r["correct"])) < engine.PASS_SCORE:
                continue
            nid = nodes.get(r["concept_id"]) or (r["concept_id"] if r["concept_id"] in all_nodes else None)
            for n in (nid, item_node.get((r["concept_id"], r["item_id"]))):  # as graph.states maps evidence
                if n:
                    support.setdefault(n, []).append(r["ts"])
        for nid, s in plan_nodes.rows(db).items():  # a step given its learned lesson's state has the lesson's support
            lesson = nodes.get(s["conceptId"], s["conceptId"])
            if st.get(nid) is not None and st.get(nid) is st.get(lesson):
                support.setdefault(nid, []).extend(support.get(lesson, []))
        done = {r["node_id"] for r in db.q("SELECT DISTINCT node_id FROM knowledge_events WHERE source='legacy'")}
        out = []
        for nid in sorted(st):
            if st[nid].state != "learned" or nid in done or not support.get(nid):
                continue
            ts = max(support[nid], key=engine._ts)
            out.append(_insert(db, _event(db, nid, "known", "legacy", f"legacy:{nid}", None, None, None, None, ts)))
        rebuild(db, [e["node_id"] for e in out])
    return out
