"""Lesson checks (SPEC §57): the explain-back of a normal lesson as two questions per key part.

A card version has 1 key part (short lesson) or 2 (long lesson). Each attempt asks one part: "What is it?" and
"What is it for?", graded as two separate gradings. A part passes only on (1,1), (1,0.5) or (0.5,1); the lesson
check is complete only when every part passed. Completion is stored, never derived from scores. A failed part makes
the next attempt ask an unused part; when none is left the version needs recovery (step 6 runs it).
"""

from __future__ import annotations

import hashlib
import re

from . import graph, knowledge
from .db import DB, dumps, loads, now

QUESTIONS = {"what": "What is it?", "for": "What is it for?"}
LONG_MINUTES = 20
PASSING = {(1.0, 1.0), (1.0, 0.5), (0.5, 1.0)}


class CheckError(ValueError):
    pass


def enabled(card: dict | None) -> bool:
    """Only newly authored normal cards carry ``keyParts`` (a list, maybe empty); older cards keep one question."""
    return isinstance((card or {}).get("keyParts"), list)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "part"


def _texts(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def choose_key_parts(card: dict, minutes: float | None = None) -> list[dict]:
    """The key parts of one card version: marked ideas first (card order), then distinct sections (card order).
    Long lesson = at least 2 main sections or at least 20 minutes of reading: 2 parts; else 1."""
    sections = [s for s in card.get("sections", []) if str(s.get("heading") or "").strip()]
    n = 2 if len(sections) >= 2 or (minutes is not None and minutes >= LONG_MINUTES) else 1
    parts, seen = [], set()
    for k in card.get("keyParts") or []:
        title = str(k.get("title") or "").strip() if isinstance(k, dict) else ""
        what, purpose = (_texts(k.get("what")), _texts(k.get("for"))) if title else ([], [])
        if not title or not what or not purpose or title.lower() in seen:
            continue
        seen.add(title.lower())
        if k.get("sectionId"):
            seen.add(f'#{k["sectionId"]}')
        parts.append({"id": str(k.get("id") or f"kp-{_slug(title)}"), "title": title, "node": k.get("node"),
                      "what": what, "for": purpose})
    for s in sections:
        title = s["heading"].strip()
        if title.lower() in seen or f'#{s.get("id")}' in seen:
            continue  # a marked idea is not asked again through its section
        seen.add(title.lower())
        content = " ".join(_texts(s.get("summary") or s.get("body") or s.get("text")))[:400]
        purpose = " ".join(_texts(s.get("purpose")))[:400]
        parts.append({"id": f'sec-{s.get("id") or _slug(title)}', "title": title, "node": None,
                      "what": [f"Says what {title} is" + (f", as the lesson states: {content}" if content else "")],
                      "for": [f"Says what {title} is used for" + (f", as the lesson states: {purpose}" if purpose
                                                                 else " or why the lesson needs it")]})
    if len(parts) < n:
        raise CheckError(f"the lesson has {len(parts)} distinct key parts; it needs {n}")
    return parts[:n]


def part_passes(what: float | None, for_: float | None) -> bool:
    """Both answers graded, both at least 0.5, at least one 1. Never an average, never one answer alone."""
    if what is None or for_ is None:
        return False
    return (float(what), float(for_)) in PASSING


def _node(db: DB, cid: str, part: dict) -> str:
    """The part's idea node: a supplied existing node, else a stable node of origin lesson_check (no concept mapping)."""
    if part.get("node") and db.one("SELECT 1 FROM nodes WHERE id=?", (part["node"],)):
        return part["node"]
    nid = "lc-" + hashlib.sha256(f'{cid}\n{part["title"].lower()}'.encode("utf-8")).hexdigest()[:16]
    if not db.one("SELECT 1 FROM nodes WHERE id=?", (nid,)):
        db.conn.execute("INSERT INTO nodes(id, title, statement, kind, created_at, origin) VALUES(?,?,?,?,?,?)",
                        (nid, part["title"][:200], part["what"][0][:600], "idea", now(), "lesson_check"))
        db.conn.execute("INSERT INTO node_fts(node_id, text) VALUES(?,?)", (nid, f'{part["title"]} {part["what"][0]}'))
    return nid


def _card(db: DB, cid: str, version: int) -> dict:
    row = db.one("SELECT body FROM cards WHERE concept_id=? AND version=?", (cid, version))
    if not row:
        raise CheckError(f"unknown lesson version {cid} v{version}")
    return loads(row["body"], {})


def _version(db: DB, cid: str, version: int) -> dict:
    """The version's stored definitions; made once on first use."""
    row = db.one("SELECT * FROM lesson_check_versions WHERE concept_id=? AND lesson_version=?", (cid, version))
    if row:
        return {**row, "parts": loads(row["parts"], [])}
    card = _card(db, cid, version)
    if not enabled(card):
        raise CheckError("this lesson has no lesson check")
    c = db.one("SELECT minutes FROM concepts WHERE id=?", (cid,))
    parts = choose_key_parts(card, c["minutes"] if c else None)
    for p in parts:
        p["node"] = _node(db, cid, p)
    ts = now()
    db.conn.execute("""INSERT INTO lesson_check_versions(concept_id, lesson_version, parts, next_part, created_at, updated_at)
                       VALUES(?,?,?,?,?,?)""", (cid, version, dumps(parts), parts[0]["id"], ts, ts))
    return _version(db, cid, version)


def _checks(db: DB, cid: str, version: int) -> list[dict]:
    return db.q("SELECT * FROM lesson_checks WHERE concept_id=? AND lesson_version=? AND voided=0 ORDER BY attempt",
                (cid, version))


def _progress(parts: list[dict], checks: list[dict]) -> tuple[str | None, str | None, bool]:
    """(next part, part needing recovery, complete). Unused = a designated part without an attempt."""
    passed = {c["part_id"] for c in checks if c["status"] == "passed"}
    tried = {c["part_id"] for c in checks}
    open_ = [p["id"] for p in parts if p["id"] not in passed]
    if not open_:
        return None, None, True
    unused = [p for p in open_ if p not in tried]
    if unused:
        return unused[0], None, False
    if any(c["status"] == "pending" for c in checks):
        return None, None, False
    return None, open_[0], False


def start_attempt(db: DB, cid: str, version: int) -> dict:
    """The open attempt of this version, or a new one on the next part."""
    with graph._writing(db):
        v = _version(db, cid, version)
        if v["complete"]:
            raise CheckError("this lesson check is complete")
        open_ = db.one("""SELECT * FROM lesson_checks WHERE concept_id=? AND lesson_version=? AND voided=0
                          AND status='pending' AND submitted=0""", (cid, version))
        if open_:
            return open_
        if v["recovery_part"]:
            raise CheckError("this lesson check needs recovery first")
        if not v["next_part"]:
            raise CheckError("a pair is still being graded")
        part = next(p for p in v["parts"] if p["id"] == v["next_part"])
        n = db.conn.execute("SELECT COALESCE(MAX(attempt), 0) + 1 FROM lesson_checks WHERE concept_id=? AND lesson_version=?",
                            (cid, version)).fetchone()[0]
        ts = now()
        db.conn.execute("""INSERT INTO lesson_checks(concept_id, lesson_version, part_id, part_title, node_id, attempt, status,
                           created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (cid, version, part["id"], part["title"], part["node"], n, "pending", ts, ts))
        db.conn.execute("UPDATE lesson_check_versions SET next_part=NULL, updated_at=? WHERE concept_id=? AND lesson_version=?",
                        (ts, cid, version))
        return db.one("SELECT * FROM lesson_checks WHERE concept_id=? AND lesson_version=? AND attempt=?", (cid, version, n))


def submit_pair(db: DB, check_id: int, answers: dict, confidence: float | None = None) -> list[int]:
    """Save both answers with their own question and rubric snapshot; returns the two grading ids (what, for)."""
    texts = {k: (answers or {}).get(k) for k in QUESTIONS}
    if not all(isinstance(t, str) and t.strip() for t in texts.values()):
        raise CheckError("answer both questions")
    with graph._writing(db):
        c = db.one("SELECT * FROM lesson_checks WHERE id=?", (check_id,))
        if not c or c["voided"] or c["status"] != "pending":
            raise CheckError("this check is not open")
        if not db.conn.execute("UPDATE lesson_checks SET submitted=1, updated_at=? WHERE id=? AND submitted=0",
                               (now(), check_id)).rowcount:
            raise CheckError("this check was already answered")
        v = _version(db, c["concept_id"], c["lesson_version"])
        part = next(p for p in v["parts"] if p["id"] == c["part_id"])
        ids, ts = [], now()
        for q, label in QUESTIONS.items():
            ids.append(db.conn.execute(
                """INSERT INTO gradings(ts, concept_id, item_id, answer, status, confidence, check_id, question, question_text, rubric)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (ts, c["concept_id"], f'{c["part_id"]}:{q}', texts[q].strip()[:4000], "pending", confidence, check_id, q,
                 f'{label} {part["title"]}', dumps(part[q]))).lastrowid)
    return ids


def gradable(db: DB, grading_id: int) -> bool:
    """A linked grading may still take a grade: its pair is open and the row is not graded or voided."""
    g = db.one("SELECT status, check_id FROM gradings WHERE id=?", (grading_id,))
    c = g and db.one("SELECT status, voided FROM lesson_checks WHERE id=?", (g["check_id"],))
    return bool(c and g["status"] in ("pending", "ungraded") and c["status"] == "pending" and not c["voided"])


def apply_grades(db: DB, check_id: int) -> bool:
    """Finish a pair once both answers are graded: store pass/fail, write knowledge events, move the version on.
    Again (a duplicate job) does nothing. Returns True only when this call completed the lesson check."""
    with graph._writing(db):
        c = db.one("SELECT * FROM lesson_checks WHERE id=?", (check_id,))
        gs = {g["question"]: g for g in db.q("SELECT * FROM gradings WHERE check_id=?", (check_id,))}
        if not c or c["voided"] or c["status"] != "pending" or any(gs.get(q, {}).get("status") != "graded" for q in QUESTIONS):
            return False
        passed = part_passes(gs["what"]["score"], gs["for"]["score"])
        for q in QUESTIONS:
            knowledge.record(db, c["node_id"], "known" if passed else "gap", "lesson_check", f'grading:{gs[q]["id"]}',
                             gap_depth=None if passed else "small", parent_ref=f'lesson:{c["concept_id"]}')
        db.conn.execute("UPDATE lesson_checks SET status=?, updated_at=? WHERE id=?",
                        ("passed" if passed else "failed", now(), check_id))
        return _advance(db, c["concept_id"], c["lesson_version"])


def _advance(db: DB, cid: str, version: int) -> bool:
    v = _version(db, cid, version)
    checks = _checks(db, cid, version)
    nxt, recovery, complete = _progress(v["parts"], checks)
    ts = now()
    if recovery:  # the last failed attempt of that part carries the explicit state
        last = [c for c in checks if c["part_id"] == recovery and c["status"] == "failed"]
        if last:
            db.conn.execute("UPDATE lesson_checks SET status='needs_recovery' WHERE id=?", (last[-1]["id"],))
    db.conn.execute("""UPDATE lesson_check_versions SET next_part=?, recovery_part=?, updated_at=?
                       WHERE concept_id=? AND lesson_version=?""", (nxt, recovery, ts, cid, version))
    if not complete:
        return False
    return bool(db.conn.execute("""UPDATE lesson_check_versions SET complete=1, completed_at=?
                                   WHERE concept_id=? AND lesson_version=? AND complete=0""", (ts, cid, version)).rowcount)


def record_completion(db: DB, cid: str, version: int) -> bool:
    """The one passing evidence row of a completed version, on the version's explain item. Returns progress'
    "finished" flag."""
    from . import progress
    body = _card(db, cid, version)
    item = next((s["explain"]["id"] for s in body.get("sections", []) if (s.get("explain") or {}).get("id")), "lesson-check")
    finished = progress.record_evidence(db, cid, item, 1.0)
    eid = db.one("SELECT MAX(id) AS id FROM evidence WHERE concept_id=? AND item_id=?", (cid, item))["id"]
    db.x("UPDATE lesson_check_versions SET evidence_id=? WHERE concept_id=? AND lesson_version=?", (eid, cid, version))
    return finished


def void_check(db: DB, check_id: int) -> None:
    """Undo one attempt: void its knowledge events (both grading refs) and, if it completed the version, the
    completion evidence. Its gradings can never be graded again. Again: nothing more to do."""
    with graph._writing(db):
        c = db.one("SELECT * FROM lesson_checks WHERE id=?", (check_id,))
        if not c or c["voided"]:
            return
        for g in db.q("SELECT id FROM gradings WHERE check_id=?", (check_id,)):
            knowledge.void(db, [f'grading:{g["id"]}'])
        db.conn.execute("UPDATE gradings SET status='voided' WHERE check_id=?", (check_id,))
        db.conn.execute("UPDATE lesson_checks SET voided=1, updated_at=? WHERE id=?", (now(), check_id))
        v = _version(db, c["concept_id"], c["lesson_version"])
        if v["complete"] and c["status"] == "passed":
            if v["evidence_id"]:
                db.conn.execute("UPDATE evidence SET voided=1 WHERE id=?", (v["evidence_id"],))
            db.conn.execute("""UPDATE lesson_check_versions SET complete=0, completed_at=NULL, evidence_id=NULL
                               WHERE concept_id=? AND lesson_version=?""", (c["concept_id"], c["lesson_version"]))
        for o in _checks(db, c["concept_id"], c["lesson_version"]):  # recovery is recomputed from what is left
            if o["status"] == "needs_recovery":
                db.conn.execute("UPDATE lesson_checks SET status='failed' WHERE id=?", (o["id"],))
        _advance(db, c["concept_id"], c["lesson_version"])


def view(db: DB, cid: str, version: int) -> dict | None:
    """The public check state of one card version (no rubrics). Never creates attempts or calls a model."""
    row = db.one("SELECT * FROM lesson_check_versions WHERE concept_id=? AND lesson_version=?", (cid, version))
    if not row:
        return None
    parts = loads(row["parts"], [])
    checks = _checks(db, cid, version)
    grades: dict[int, dict] = {}
    for g in db.q("SELECT * FROM gradings WHERE check_id IN (SELECT id FROM lesson_checks WHERE concept_id=? AND lesson_version=?)",
                  (cid, version)):
        grades.setdefault(g["check_id"], {})[g["question"]] = {
            "id": g["id"], "questionId": g["question"], "question": g["question_text"], "status": g["status"],
            "answer": g["answer"], "score": g["score"], "feedback": g["feedback"], "missing": loads(g["missing"], []),
            "followup": g["followup"]}
    return {"conceptId": cid, "lessonVersion": version, "complete": bool(row["complete"]), "nextPart": row["next_part"],
            "needsRecovery": row["recovery_part"], "questions": dict(QUESTIONS),
            "parts": [{"id": p["id"], "title": p["title"],
                       "passed": any(c["part_id"] == p["id"] and c["status"] == "passed" for c in checks)} for p in parts],
            "attempts": [{"checkId": c["id"], "pairId": c["id"], "attempt": c["attempt"], "partId": c["part_id"],
                          "partTitle": c["part_title"], "status": c["status"], "submitted": bool(c["submitted"]),
                          "questions": grades.get(c["id"], {})} for c in checks]}
