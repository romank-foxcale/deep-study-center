"""Ladder versions, knowledge events and the replayed profile (dsc.knowledge, SPEC §56)."""

import copy
import sqlite3
from datetime import date

import pytest

from dsc import actions, bookstudy, climb, graph, knowledge, providers, seed, session
from dsc.db import DB, dumps
from dsc.seed import seed_demo

TRUSTED = {"correct": True, "confidence": 0.9}
GUESSED = {"correct": True, "confidence": 0.5}
MISS = {"correct": False, "confidence": 0.9}
NEW_TABLES = ("ladders", "ladder_rungs", "knowledge_events", "knowledge_profile")


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "study.db")
    d.x("INSERT INTO nodes(id, title, statement, kind, created_at, origin) VALUES('n-vec', 'Vectors (map)', 'kept', "
        "'concept', '2026-01-01T00:00:00+00:00', 'session')")
    return d


def ladder(**over):
    base = {"topic": "Linear maps", "topic_level": 4, "cap": 5, "rungs": [
        {"id": "n-vec", "title": "Vectors", "statement": "Arrows with a size and a direction.", "level": 1,
         "branch": "alg", "prereqs": []},
        {"id": "idea-span", "title": "Span", "statement": "Every combination of some vectors.", "level": 2.5,
         "branch": "alg", "prereqs": ["n-vec"]},
        {"id": "idea-basis", "title": "Basis", "statement": "A smallest spanning set.", "level": 4,
         "branch": "alg", "prereqs": ["idea-span", "n-vec"]},
        {"id": "idea-grid", "title": "Grid pictures", "statement": "A map moves the grid.", "level": 2,
         "branch": "geo", "prereqs": []}]}
    base.update(over)
    return base


def count(db, table):
    return db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]


def q(qid, level, idea, branch):
    return {"id": qid, "branch_id": branch, "idea_id": idea, "level": level, "option_count": 4}


def run(state, bank, *events):
    for e in events:
        state = climb.transition(state, e, bank)
    return state


def ask(branch, qid, answer):
    return [{"kind": "next", "branch": branch}, {"kind": "answer", "id": qid, **answer}]


def prof(db, nid):
    rows = knowledge.profile(db, [nid])
    return rows[0] if rows else None


def brief(row):
    return {k: row[k] for k in ("state", "gap_depth", "supported_at", "source", "confidence")}


# ---------------------------------------------------------------- save_ladder

def test_same_ladder_gives_same_version(db):
    a = knowledge.save_ladder(db, ladder())
    assert knowledge.save_ladder(db, ladder()) == a
    assert count(db, "ladders") == 1 and count(db, "ladder_rungs") == 4


def test_reordered_rungs_prereqs_and_int_float_levels_are_the_same_version(db):
    a = knowledge.save_ladder(db, ladder())
    other = ladder()
    other["rungs"] = list(reversed(other["rungs"]))  # grid, basis, span, vec
    other["rungs"][1]["prereqs"] = ["n-vec", "idea-span", "n-vec"]  # idea-basis: reordered, repeated
    other["rungs"][3]["level"] = 1.0  # n-vec
    assert knowledge.save_ladder(db, other) == a
    assert knowledge.save_ladder(db, ladder(topic_level=4.0, cap=5.0)) == a
    assert count(db, "ladders") == 1


@pytest.mark.parametrize("field,value", [("title", "Spans"), ("statement", "All combinations."), ("level", 2.0),
                                         ("branch", "geo"), ("prereqs", [])])
def test_a_changed_rung_field_makes_a_new_version_and_keeps_the_old(db, field, value):
    a = knowledge.save_ladder(db, ladder())
    changed = ladder()
    changed["rungs"][1][field] = value  # idea-span
    b = knowledge.save_ladder(db, changed)
    assert b != a and count(db, "ladders") == 2
    old = db.one("SELECT * FROM ladder_rungs WHERE ladder_id=? AND node_id='idea-span'", (a,))
    assert (old["title"], old["statement"], old["level"], old["branch"], old["prereqs"]) == (
        "Span", "Every combination of some vectors.", 2.5, "alg", '["n-vec"]')


@pytest.mark.parametrize("over", [{"topic": "Linear algebra"}, {"topic_level": 3, "cap": 4}])
def test_changed_topic_metadata_makes_a_new_version(db, over):
    a = knowledge.save_ladder(db, ladder())
    assert knowledge.save_ladder(db, ladder(**over)) != a
    assert count(db, "ladders") == 2


def test_existing_nodes_are_reused_and_new_ideas_enter_the_graph(db):
    knowledge.save_ladder(db, ladder())
    vec = db.one("SELECT title, statement, origin FROM nodes WHERE id='n-vec'")
    assert vec == {"title": "Vectors (map)", "statement": "kept", "origin": "session"}
    span = db.one("SELECT title, statement, origin FROM nodes WHERE id='idea-span'")
    assert span == {"title": "Span", "statement": "Every combination of some vectors.", "origin": "climb"}
    assert db.one("SELECT text FROM node_fts WHERE node_id='idea-span'")["text"] == "Span Every combination of some vectors."
    assert count(db, "nodes") == 4
    assert [n["id"] for n in graph.candidates(db, "basis spanning")] == ["idea-basis"]


def bad_rung(i, **over):
    lad = ladder()
    lad["rungs"][i].update(over)
    return lad


@pytest.mark.parametrize("bad", [
    ladder(topic=""), ladder(topic_level=0, cap=1), ladder(cap=6), ladder(rungs=[]),
    bad_rung(1, id="n-vec"), bad_rung(1, title=""), bad_rung(1, statement=None), bad_rung(1, level=5.5),
    bad_rung(1, level=0.5), bad_rung(1, level=float("nan")), bad_rung(1, level=True), bad_rung(1, branch=""),
    bad_rung(1, prereqs=["idea-missing"]), bad_rung(1, prereqs=["idea-span"]), bad_rung(1, prereqs="n-vec")])
def test_invalid_ladders_are_rejected_without_writes(db, bad):
    with pytest.raises(ValueError):
        knowledge.save_ladder(db, bad)
    assert (count(db, "ladders"), count(db, "ladder_rungs"), count(db, "nodes")) == (0, 0, 1)


# ---------------------------------------------------------------- record_climb

def climb_bank():
    return [q("q-vec", 1, "n-vec", "alg"), q("q-span", 2, "idea-span", "alg"), q("q-grid", 2, "idea-grid", "geo")]


def test_climb_records_known_uncertain_and_gap_at_the_rung_level(db, monkeypatch):
    lid = knowledge.save_ladder(db, ladder())
    monkeypatch.setattr(knowledge, "now", lambda: "2026-03-01T10:00:00+00:00")
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(),
             *ask("alg", "q-vec", TRUSTED), *ask("alg", "q-span", MISS), *ask("geo", "q-grid", GUESSED))
    out = knowledge.record_climb(db, lid, st, "climb-1")
    got = {e["node_id"]: (e["state"], e["gap_depth"], e["level"], e["ladder_id"], e["source"], e["source_ref"],
                          e["confidence"], e["ts"]) for e in out}
    ts = "2026-03-01T10:00:00+00:00"
    assert got == {"n-vec": ("known", None, 1.0, lid, "climb", "climb-1", None, ts),
                   # asked at 2 (an easier form), stored at the idea's level on this ladder
                   "idea-span": ("gap", "small", 2.5, lid, "climb", "climb-1", None, ts),
                   "idea-grid": ("uncertain", None, 2.0, lid, "climb", "climb-1", None, ts)}
    assert count(db, "knowledge_events") == 3  # idea-basis was never asked


@pytest.mark.parametrize("guides,depth", [
    ([{"kind": "hint", "id": "q-a"}, {"kind": "retry", "id": "q-a", "correct": True}], "small"),
    ([{"kind": "guidance", "id": "q-a", "correct": False}, {"kind": "retry", "id": "q-a", "correct": True}], "medium"),
    ([{"kind": "retry", "id": "q-a", "correct": False}], "deep")])
def test_climb_records_each_gap_depth_and_a_guided_success_stays_a_gap(db, guides, depth):
    lid = knowledge.save_ladder(db, {"topic": "Sets", "topic_level": 1, "cap": 2, "rungs": [
        {"id": "idea-a", "title": "A", "statement": "", "level": 1, "branch": "b", "prereqs": []}]})
    bank = [q("q-a", 1, "idea-a", "b")]
    st = run(climb.start(1, {"b": 1}), bank, *ask("b", "q-a", MISS), *guides)
    out = knowledge.record_climb(db, lid, st, "climb-1")
    assert [(e["node_id"], e["state"], e["gap_depth"], e["level"]) for e in out] == [("idea-a", "gap", depth, 1.0)]
    assert prof(db, "idea-a")["state"] == "gap"


def test_a_pending_question_writes_nothing(db):
    lid = knowledge.save_ladder(db, ladder())
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(), {"kind": "next", "branch": "alg"})
    assert st["pending"] == "q-vec"
    assert knowledge.record_climb(db, lid, st, "climb-1") == []
    assert count(db, "knowledge_events") == 0


def test_exhaustion_writes_no_noob_and_no_gap(db):
    lid = knowledge.save_ladder(db, ladder())
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(), *ask("geo", "q-grid", GUESSED),
             {"kind": "next", "branch": "geo"})
    assert st["branches"]["geo"]["reason"] == "exhausted"
    out = knowledge.record_climb(db, lid, st, "climb-1")
    assert [(e["node_id"], e["state"]) for e in out] == [("idea-grid", "uncertain")]


def test_the_question_limit_writes_only_what_was_tested(db):
    rungs = [{"id": f"idea-u{i:02}", "title": f"U{i}", "statement": "", "level": 1, "branch": "b", "prereqs": []}
             for i in range(13)]
    lid = knowledge.save_ladder(db, {"topic": "Sets", "topic_level": 1, "cap": 2, "rungs": rungs})
    bank = [q(f"q-{i:02}", 1, f"idea-u{i:02}", "b") for i in range(13)]
    st = climb.start(1, {"b": 1})
    for i in range(12):
        st = run(st, bank, *ask("b", f"q-{i:02}", GUESSED))
    assert st["branches"]["b"]["reason"] == "question_limit"
    out = knowledge.record_climb(db, lid, st, "climb-1")
    assert len(out) == 12 and {e["state"] for e in out} == {"uncertain"}
    assert "idea-u12" not in {e["node_id"] for e in out}


def test_an_unknown_idea_writes_nothing_at_all(db):
    lid = knowledge.save_ladder(db, ladder())
    bank = climb_bank() + [q("q-ax", 2, "idea-elsewhere", "geo")]  # asked before q-grid (lowest free id)
    st = run(climb.start(4, {"alg": 1, "geo": 2}), bank, *ask("alg", "q-vec", TRUSTED), *ask("geo", "q-ax", MISS))
    with pytest.raises(ValueError):
        knowledge.record_climb(db, lid, st, "climb-1")
    assert count(db, "knowledge_events") == 0 and count(db, "knowledge_profile") == 0


def test_a_branch_mismatch_writes_nothing_at_all(db):
    lid = knowledge.save_ladder(db, ladder())
    bank = climb_bank() + [q("q-ax", 2, "idea-span", "geo")]  # idea-span is on branch alg
    st = run(climb.start(4, {"alg": 1, "geo": 2}), bank, *ask("alg", "q-vec", TRUSTED), *ask("geo", "q-ax", MISS))
    with pytest.raises(ValueError):
        knowledge.record_climb(db, lid, st, "climb-1")
    assert count(db, "knowledge_events") == 0


def test_the_same_climb_reference_does_not_duplicate_or_refresh(db, monkeypatch):
    lid = knowledge.save_ladder(db, ladder())
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(), *ask("alg", "q-vec", TRUSTED))
    monkeypatch.setattr(knowledge, "now", lambda: "2026-03-01T10:00:00+00:00")
    first = knowledge.record_climb(db, lid, st, "climb-1")
    monkeypatch.setattr(knowledge, "now", lambda: "2026-03-02T10:00:00+00:00")
    assert knowledge.record_climb(db, lid, st, "climb-1") == first
    assert count(db, "knowledge_events") == 1
    assert prof(db, "n-vec")["supported_at"] == "2026-03-01T10:00:00+00:00"
    knowledge.record_climb(db, lid, st, "climb-2")
    assert count(db, "knowledge_events") == 2
    assert prof(db, "n-vec")["supported_at"] == "2026-03-02T10:00:00+00:00"


# ---------------------------------------------------------------- record validation

@pytest.mark.parametrize("args,kw", [
    (("n-vec", "noob", "practice", "r"), {}),
    (("n-vec", "known", "hint", "r"), {}),
    (("n-vec", "known", "retry", "r"), {}),
    (("n-vec", "known", "feedback", "r"), {}),
    (("n-vec", "gap", "practice", "r"), {}),                              # a gap needs its depth
    (("n-vec", "gap", "practice", "r"), {"gap_depth": "huge"}),
    (("n-vec", "known", "practice", "r"), {"gap_depth": "small"}),
    (("n-vec", "known", "practice", "r"), {"confidence": 1.5}),
    (("n-vec", "known", "practice", "r"), {"confidence": True}),
    (("n-vec", "known", "practice", "r"), {"confidence": float("nan")}),
    (("n-vec", "known", "practice", "r"), {"level": 1}),                  # a level only on a ladder
    (("n-vec", "known", "climb", "r"), {}),                               # a climb is on a ladder
    (("n-vec", "gap", "legacy", "r"), {"gap_depth": "small"}),            # never a gap from old data
    (("n-vec", "known", "practice", "r"), {"ladder_id": "ladder-none"}),
    (("idea-gone", "known", "practice", "r"), {}),
    (("n-vec", "known", "practice", ""), {}),
    (("n-vec", "known", "practice", "r"), {"ts": "yesterday"})])
def test_invalid_records_are_rejected(db, args, kw):
    with pytest.raises(ValueError):
        knowledge.record(db, *args, **kw)
    assert count(db, "knowledge_events") == 0


def test_a_record_off_the_ladder_or_at_another_level_is_rejected(db):
    lid = knowledge.save_ladder(db, ladder())
    db.x("INSERT INTO nodes(id, title, created_at) VALUES('n-other', 'Other', '2026-01-01T00:00:00+00:00')")
    with pytest.raises(ValueError):
        knowledge.record(db, "n-other", "known", "climb", "r", ladder_id=lid)
    with pytest.raises(ValueError):  # the presentation level of an easier question
        knowledge.record(db, "idea-span", "known", "climb", "r", ladder_id=lid, level=2)
    e = knowledge.record(db, "idea-span", "known", "climb", "r", ladder_id=lid, level=2.5)
    assert e["level"] == 2.5 and count(db, "knowledge_events") == 1


def test_the_schema_rejects_invalid_rows(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.x("INSERT INTO knowledge_events(ts, node_id, state, source) VALUES('2026-01-01T00:00:00+00:00', 'n-vec', "
             "'noob', 'practice')")
    with pytest.raises(sqlite3.IntegrityError):
        db.x("INSERT INTO knowledge_events(ts, node_id, state, source) VALUES('2026-01-01T00:00:00+00:00', 'n-vec', "
             "'known', 'hint')")
    with pytest.raises(sqlite3.IntegrityError):
        db.x("INSERT INTO knowledge_events(ts, node_id, state, gap_depth, source) VALUES('2026-01-01T00:00:00+00:00', "
             "'n-vec', 'known', 'small', 'practice')")


# ---------------------------------------------------------------- projection

def rec(db, state, source, ts, **kw):
    return knowledge.record(db, "n-vec", state, source, f"{source}-{ts}", ts=ts, **kw)


def test_newest_event_wins(db):
    rec(db, "known", "explain_back", "2026-01-01T10:00:00+00:00", confidence=0.6)
    rec(db, "known", "practice", "2026-01-02T10:00:00+00:00", confidence=0.8)
    assert brief(prof(db, "n-vec")) == {"state": "known", "gap_depth": None, "supported_at": "2026-01-02T10:00:00+00:00",
                                        "source": "practice", "confidence": 0.8}


def test_a_climb_miss_overrides_an_older_known(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "known", "legacy", "2026-01-01T10:00:00+00:00")
    rec(db, "known", "practice", "2026-01-02T10:00:00+00:00", confidence=0.9)
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="medium")
    assert brief(prof(db, "n-vec")) == {"state": "gap", "gap_depth": "medium", "supported_at": "2026-02-01T10:00:00+00:00",
                                        "source": "climb", "confidence": None}


@pytest.mark.parametrize("source", ["lesson_check", "explain_back", "practice"])
def test_a_later_independent_known_clears_a_gap(db, source):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="deep")
    rec(db, "known", source, "2026-03-01T10:00:00+00:00", confidence=0.7)
    assert brief(prof(db, "n-vec")) == {"state": "known", "gap_depth": None, "supported_at": "2026-03-01T10:00:00+00:00",
                                        "source": source, "confidence": 0.7}


def test_a_later_climb_known_clears_a_gap(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="deep")
    rec(db, "known", "climb", "2026-03-01T10:00:00+00:00", ladder_id=lid)
    assert prof(db, "n-vec")["state"] == "known"


def test_legacy_known_does_not_clear_a_gap(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="small")
    rec(db, "known", "legacy", "2026-03-01T10:00:00+00:00")
    assert brief(prof(db, "n-vec")) == {"state": "gap", "gap_depth": "small", "supported_at": "2026-02-01T10:00:00+00:00",
                                        "source": "climb", "confidence": None}


def test_a_guided_retry_hint_or_feedback_neither_clears_a_gap_nor_refreshes_its_date(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="small")
    for state in ("known", "gap"):
        assert rec(db, state, "practice", "2026-03-01T10:00:00+00:00", independent=False,
                   gap_depth="small" if state == "gap" else None) is None
    assert count(db, "knowledge_events") == 1
    assert prof(db, "n-vec")["supported_at"] == "2026-02-01T10:00:00+00:00"
    assert prof(db, "n-vec")["state"] == "gap"


def test_uncertain_does_not_override_known(db):
    rec(db, "known", "practice", "2026-01-01T10:00:00+00:00", confidence=0.9)
    rec(db, "uncertain", "practice", "2026-02-01T10:00:00+00:00", confidence=0.3)
    assert brief(prof(db, "n-vec")) == {"state": "known", "gap_depth": None, "supported_at": "2026-01-01T10:00:00+00:00",
                                        "source": "practice", "confidence": 0.9}


def test_uncertain_does_not_clear_a_gap(db):
    rec(db, "gap", "lesson_check", "2026-01-01T10:00:00+00:00", gap_depth="medium")
    rec(db, "uncertain", "practice", "2026-02-01T10:00:00+00:00")
    assert (prof(db, "n-vec")["state"], prof(db, "n-vec")["supported_at"]) == ("gap", "2026-01-01T10:00:00+00:00")


def test_uncertain_overrides_untested_and_keeps_its_first_date(db):
    rec(db, "untested", "practice", "2026-01-01T10:00:00+00:00")
    rec(db, "uncertain", "practice", "2026-02-01T10:00:00+00:00", confidence=0.4)
    rec(db, "uncertain", "explain_back", "2026-03-01T10:00:00+00:00", confidence=0.2)
    assert brief(prof(db, "n-vec")) == {"state": "uncertain", "gap_depth": None,
                                        "supported_at": "2026-02-01T10:00:00+00:00", "source": "practice",
                                        "confidence": 0.4}


def test_untested_is_newest_wins_outside_a_gap(db):
    rec(db, "known", "practice", "2026-01-01T10:00:00+00:00")
    rec(db, "untested", "practice", "2026-02-01T10:00:00+00:00")
    assert prof(db, "n-vec")["state"] == "untested"


def test_untested_does_not_clear_a_gap(db):
    rec(db, "gap", "practice", "2026-01-01T10:00:00+00:00", gap_depth="deep")
    rec(db, "untested", "practice", "2026-02-01T10:00:00+00:00")
    assert (prof(db, "n-vec")["state"], prof(db, "n-vec")["gap_depth"]) == ("gap", "deep")


def test_a_backdated_event_is_replayed_in_time_order(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "known", "practice", "2026-03-01T10:00:00+00:00")
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="small")  # inserted later, older
    assert (prof(db, "n-vec")["state"], prof(db, "n-vec")["supported_at"]) == ("known", "2026-03-01T10:00:00+00:00")


def test_equal_timestamps_are_replayed_in_insert_order(db):
    lid = knowledge.save_ladder(db, ladder())
    rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="small")
    knowledge.record(db, "n-vec", "known", "practice", "p-2", ts="2026-02-01T10:00:00+00:00")
    assert prof(db, "n-vec")["state"] == "known"
    knowledge.record(db, "n-vec", "gap", "climb", "c-3", ts="2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="deep")
    assert (prof(db, "n-vec")["state"], prof(db, "n-vec")["gap_depth"]) == ("gap", "deep")


def test_timezone_offsets_are_normalized_to_utc(db):
    lid = knowledge.save_ladder(db, ladder())
    a = rec(db, "known", "practice", "2026-01-01T12:00:00+02:00")  # 10:00 UTC
    b = rec(db, "gap", "climb", "2026-01-01T11:00:00+00:00", ladder_id=lid, gap_depth="small")
    assert (a["ts"], b["ts"]) == ("2026-01-01T10:00:00+00:00", "2026-01-01T11:00:00+00:00")
    assert prof(db, "n-vec")["state"] == "gap"
    c = rec(db, "known", "practice", "2026-01-01T11:30:00")  # no offset: UTC
    assert c["ts"] == "2026-01-01T11:30:00+00:00" and prof(db, "n-vec")["state"] == "known"
    assert [e["ts"] for e in knowledge.history(db, "n-vec")] == [
        "2026-01-01T10:00:00+00:00", "2026-01-01T11:00:00+00:00", "2026-01-01T11:30:00+00:00"]


def test_voiding_the_newest_event_restores_the_earlier_one_and_voiding_all_removes_the_row(db):
    lid = knowledge.save_ladder(db, ladder())
    a = rec(db, "known", "practice", "2026-01-01T10:00:00+00:00", confidence=0.8)
    b = rec(db, "gap", "climb", "2026-02-01T10:00:00+00:00", ladder_id=lid, gap_depth="small")
    db.x("UPDATE knowledge_events SET voided=1 WHERE id=?", (b["id"],))
    assert brief(prof(db, "n-vec")) == {"state": "known", "gap_depth": None, "supported_at": "2026-01-01T10:00:00+00:00",
                                        "source": "practice", "confidence": 0.8}
    db.x("UPDATE knowledge_events SET voided=1 WHERE id=?", (a["id"],))
    knowledge.rebuild(db)
    assert count(db, "knowledge_profile") == 0 and knowledge.profile(db) == []
    assert [e["voided"] for e in knowledge.history(db, "n-vec")] == [1, 1]  # history keeps voided events


def test_best_known_level_stays_with_its_ladder(db):
    a = knowledge.save_ladder(db, ladder())
    other = ladder(topic="Tensors")
    other["rungs"][0]["level"] = 3  # n-vec at 3 here
    c = knowledge.save_ladder(db, other)
    rec(db, "known", "climb", "2026-01-01T10:00:00+00:00", ladder_id=c)
    rec(db, "known", "climb", "2026-01-02T10:00:00+00:00", ladder_id=a)
    row = prof(db, "n-vec")
    assert (row["best_level"], row["best_ladder_id"]) == (3.0, c)
    other["rungs"][0]["level"] = 3.0
    other["topic"] = "Fields"
    d = knowledge.save_ladder(db, other)
    rec(db, "known", "climb", "2026-01-03T10:00:00+00:00", ladder_id=d)  # equal level: the later event
    row = prof(db, "n-vec")
    assert (row["best_level"], row["best_ladder_id"]) == (3.0, d)


# ---------------------------------------------------------------- level_on

def two_ladders(db):
    a = knowledge.save_ladder(db, {"topic": "A", "topic_level": 4, "cap": 5, "rungs": [
        {"id": "n-x", "title": "X", "statement": "", "level": 3, "branch": "alg", "prereqs": []}]})
    b = knowledge.save_ladder(db, {"topic": "B", "topic_level": 5, "cap": 6, "rungs": [
        {"id": "n-x", "title": "X", "statement": "", "level": 5, "branch": "alg", "prereqs": []},
        {"id": "n-y", "title": "Y", "statement": "", "level": 2, "branch": "geo", "prereqs": []}]})
    return a, b


def test_level_on_maps_known_nodes_through_the_requested_ladder(db):
    a, b = two_ladders(db)
    knowledge.record(db, "n-x", "known", "climb", "climb-1", ladder_id=a)
    assert knowledge.level_on(db, a) == {"alg": 3.0}
    assert knowledge.level_on(db, b) == {"alg": 5.0, "geo": None}


def test_level_on_ignores_nodes_absent_from_the_ladder(db):
    a, b = two_ladders(db)
    c = knowledge.save_ladder(db, {"topic": "C", "topic_level": 4, "cap": 5, "rungs": [
        {"id": "n-z", "title": "Z", "statement": "", "level": 2, "branch": "alg", "prereqs": []}]})
    knowledge.record(db, "n-x", "known", "climb", "climb-1", ladder_id=b)
    knowledge.record(db, "n-z", "known", "practice", "p-1")
    assert knowledge.level_on(db, a) == {"alg": 3.0}
    assert knowledge.level_on(db, c) == {"alg": 2.0}
    knowledge.record(db, "n-z", "gap", "climb", "climb-2", ladder_id=c, gap_depth="small")
    assert knowledge.level_on(db, c) == {"alg": None}
    with pytest.raises(ValueError):
        knowledge.level_on(db, "ladder-none")


# ---------------------------------------------------------------- rebuild

def raw_event(db, nid, state, ts, **kw):
    cols = {"ts": ts, "node_id": nid, "state": state, "source": "practice", "source_ref": "raw", **kw}
    db.x(f"INSERT INTO knowledge_events({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", list(cols.values()))


def two_nodes(db):
    db.x("INSERT INTO nodes(id, title, created_at) VALUES('n-b', 'B', '2026-01-01T00:00:00+00:00')")
    knowledge.record(db, "n-vec", "known", "practice", "p-1", ts="2026-01-01T10:00:00+00:00")
    knowledge.record(db, "n-b", "known", "practice", "p-2", ts="2026-01-01T10:00:00+00:00")


def test_rebuild_writes_only_nodes_whose_events_changed(db):
    two_nodes(db)
    before_b = db.one("SELECT * FROM knowledge_profile WHERE node_id='n-b'")
    raw_event(db, "n-vec", "untested", "2026-02-01T10:00:00+00:00")
    changes = db.conn.total_changes
    knowledge.rebuild(db)
    assert db.conn.total_changes - changes == 1
    assert db.one("SELECT state FROM knowledge_profile WHERE node_id='n-vec'")["state"] == "untested"
    assert db.one("SELECT * FROM knowledge_profile WHERE node_id='n-b'") == before_b
    changes = db.conn.total_changes
    knowledge.rebuild(db)
    assert db.conn.total_changes == changes


def test_rebuild_of_a_subset_touches_only_that_subset_and_empty_means_no_work(db):
    two_nodes(db)
    raw_event(db, "n-vec", "untested", "2026-02-01T10:00:00+00:00")
    raw_event(db, "n-b", "untested", "2026-02-01T10:00:00+00:00")
    changes = db.conn.total_changes
    knowledge.rebuild(db, [])
    assert db.conn.total_changes == changes
    knowledge.rebuild(db, ["n-vec"])
    assert db.conn.total_changes - changes == 1
    state = {r["node_id"]: r["state"] for r in db.q("SELECT node_id, state FROM knowledge_profile")}
    assert state == {"n-vec": "untested", "n-b": "known"}
    assert prof(db, "n-b")["state"] == "untested"  # profile refreshes a stale requested row


def test_full_rebuild_from_empty_equals_incremental(db):
    lid = knowledge.save_ladder(db, ladder())
    knowledge.record(db, "n-vec", "known", "legacy", "legacy:n-vec", ts="2026-01-01T10:00:00+00:00")
    knowledge.record(db, "n-vec", "gap", "climb", "c-1", ladder_id=lid, gap_depth="small", ts="2026-02-01T10:00:00+00:00")
    knowledge.record(db, "idea-span", "known", "climb", "c-1", ladder_id=lid, ts="2026-02-01T10:00:00+00:00")
    knowledge.record(db, "idea-grid", "uncertain", "climb", "c-1", ladder_id=lid, confidence=0.4,
                     ts="2026-02-01T10:00:00+00:00")
    knowledge.record(db, "idea-span", "known", "practice", "p-1", confidence=0.9, ts="2026-01-15T10:00:00+00:00")
    incremental = db.q("SELECT * FROM knowledge_profile ORDER BY node_id")
    assert len(incremental) == 3
    db.x("DELETE FROM knowledge_profile")
    knowledge.rebuild(db)
    assert db.q("SELECT * FROM knowledge_profile ORDER BY node_id") == incremental


# ---------------------------------------------------------------- legacy backfill

def concept(db, cid):
    db.x("INSERT INTO concepts(id, module_id, ord, title, objective) VALUES(?, 'm-1', 0, ?, 'An idea.')", (cid, cid.title()))


def answer(db, cid, item, ts, correct=1, voided=0, score=None):
    db.x("INSERT INTO evidence(ts, concept_id, item_id, kind, correct, voided, score) VALUES(?,?,?,?,?,?,?)",
         (ts, cid, item, "check", correct, voided, score))


def learned(db, cid, day=1):
    """Four right answers on four items, one a day: a node starts at P = 0.1 and is learned at the fourth
    (P 0.393, 0.745, 0.926, 0.982; the gate is 0.95 and three items)."""
    for i in range(4):
        answer(db, cid, f"q{i}", f"2026-01-{day + i:02}T10:00:00+00:00")


def legacy(db):
    return {e["node_id"]: e["ts"] for e in db.q("SELECT * FROM knowledge_events WHERE source='legacy'")}


def test_backfill_dates_by_the_newest_passing_evidence(db):
    concept(db, "c-a")
    learned(db, "c-a")                                                  # learned on 01-04
    answer(db, "c-a", "q0", "2026-01-05T10:00:00+00:00")                # passing again
    answer(db, "c-a", "q4", "2026-01-06T10:00:00+00:00", score=0.85)    # graded, passing: the newest support
    answer(db, "c-a", "q1", "2026-01-07T10:00:00+00:00", correct=0)     # wrong: no support
    answer(db, "c-a", "q4", "2026-01-08T10:00:00+00:00", score=0.5)     # graded below the pass score
    answer(db, "c-a", "q2", "2026-01-09T10:00:00+00:00", voided=1)      # voided
    concept(db, "c-new")
    answer(db, "c-new", "q0", "2026-01-10T10:00:00+00:00")              # not learned
    out = knowledge.backfill_legacy(db)
    assert [(e["node_id"], e["state"], e["source"], e["ladder_id"], e["level"], e["confidence"], e["ts"])
            for e in out] == [("c-a", "known", "legacy", None, None, None, "2026-01-06T10:00:00+00:00")]
    assert brief(prof(db, "c-a")) == {"state": "known", "gap_depth": None, "supported_at": "2026-01-06T10:00:00+00:00",
                                      "source": "legacy", "confidence": None}


def test_backfill_covers_shared_concepts_direct_nodes_and_inherited_steps(db):
    db.x("INSERT INTO nodes(id, title, created_at, origin) VALUES('n-shared', 'Shared', '2026-01-01T00:00:00+00:00', 'concept')")
    concept(db, "c-s1")
    concept(db, "c-s2")
    graph.attach(db, "c-s1", "n-shared")
    graph.attach(db, "c-s2", "n-shared")
    learned(db, "c-s1")
    answer(db, "c-s2", "q9", "2026-01-07T10:00:00+00:00")                # the sibling's answer is the newest
    db.x("INSERT INTO nodes(id, title, created_at, origin) VALUES('n-direct', 'Direct', '2026-01-01T00:00:00+00:00', 'session')")
    for i in range(4):  # evidence on the node itself (study sessions)
        answer(db, "n-direct", f"d{i}", f"2026-02-{i + 1:02}T10:00:00+00:00")
    concept(db, "c-l")
    learned(db, "c-l", day=10)
    db.x("INSERT INTO nodes(id, title, created_at, origin, kind) VALUES('pn-c-l-k1', 'Step', '2026-01-01T00:00:00+00:00', 'plan', 'step')")
    db.x("INSERT INTO plan_nodes(concept_id, node_key, node_id, section_id, ord) VALUES('c-l', 'k1', 'pn-c-l-k1', 's-1', 0)")
    knowledge.backfill_legacy(db)
    assert legacy(db) == {"n-shared": "2026-01-07T10:00:00+00:00", "n-direct": "2026-02-04T10:00:00+00:00",
                          "c-l": "2026-01-13T10:00:00+00:00", "pn-c-l-k1": "2026-01-13T10:00:00+00:00"}


def test_backfill_runs_once_even_after_voiding(db):
    concept(db, "c-a")
    learned(db, "c-a")
    assert len(knowledge.backfill_legacy(db)) == 1
    assert knowledge.backfill_legacy(db) == []
    db.x("UPDATE knowledge_events SET voided=1")
    assert knowledge.backfill_legacy(db) == []
    assert count(db, "knowledge_events") == 1


OLD_TABLES = ("concepts", "evidence", "nodes", "concept_nodes", "placement_answers", "probe_results", "gradings")


def snapshot(path):
    con = sqlite3.connect(path)
    try:
        return {t: con.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in OLD_TABLES}
    finally:
        con.close()


def old_workspace(path):
    """A workspace from before SPEC §56: none of the new tables, no backfill marker."""
    d = DB(path)
    for t in reversed(NEW_TABLES):
        d.conn.execute(f"DROP TABLE {t}")
    d.conn.execute("DELETE FROM meta WHERE key=?", (knowledge.BACKFILLED,))
    concept(d, "c-a")
    learned(d, "c-a")
    d.x("INSERT INTO placement_answers(ts, goal_id, module_id, choice, correct) VALUES('2026-01-01T00:00:00+00:00', 'g', 'm', 1, 1)")
    d.x("INSERT INTO probe_results(goal_id, ts, assessment) VALUES('g', '2026-01-01T00:00:00+00:00', '{}')")
    d.x("INSERT INTO gradings(ts, concept_id, item_id, answer, status, score) VALUES('2026-01-02T00:00:00+00:00', 'c-a', 'e-1', 'x', 'done', 0.9)")
    graph.sync(d)
    d.conn.close()


def test_an_old_workspace_opens_keeps_its_data_and_imports_once(tmp_path):
    path = tmp_path / "old.db"
    old_workspace(path)
    before = snapshot(path)
    d = DB(path)
    assert snapshot(path) == before
    assert legacy(d) == {"c-a": "2026-01-04T10:00:00+00:00"}
    assert d.meta(knowledge.BACKFILLED) == "1"
    concept(d, "c-b")  # learned after the migration: not old data
    learned(d, "c-b", day=20)
    d.conn.close()
    d = DB(path)
    assert legacy(d) == {"c-a": "2026-01-04T10:00:00+00:00"}
    assert count(d, "knowledge_events") == 1


def test_reset_clears_the_new_tables_and_does_not_import_again(tmp_path):
    path = tmp_path / "study.db"
    d = DB(path)
    seed_demo(d)
    lid = knowledge.save_ladder(d, ladder())
    knowledge.record(d, "n-vec", "known", "climb", "c-1", ladder_id=lid)
    concept(d, "c-a")
    learned(d, "c-a")
    knowledge.backfill_legacy(d)
    assert all(count(d, t) for t in NEW_TABLES)
    seed_demo(d)  # Reset, Load demo and `dsc seed` all run this
    assert [count(d, t) for t in NEW_TABLES] == [0, 0, 0, 0]
    assert d.meta(knowledge.BACKFILLED) == "1"
    concept(d, "c-b")
    learned(d, "c-b")
    d.conn.close()
    d = DB(path)
    assert count(d, "knowledge_events") == 0 and count(d, "knowledge_profile") == 0


# ---------------------------------------------------------------- no model

def test_knowledge_makes_no_model_calls(db, monkeypatch):
    def no_model(*_a, **_k):
        raise AssertionError("a model was called")
    monkeypatch.setattr(providers, "run_with_fallback", no_model)
    lid = knowledge.save_ladder(db, ladder())
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(), *ask("alg", "q-vec", TRUSTED))
    knowledge.record_climb(db, lid, copy.deepcopy(st), "climb-1")
    knowledge.record(db, "idea-grid", "known", "practice", "p-1")
    concept(db, "c-a")
    learned(db, "c-a")
    knowledge.backfill_legacy(db)
    knowledge.rebuild(db)
    assert knowledge.level_on(db, lid) == {"alg": 1.0, "geo": 2.0}
    assert knowledge.history(db, "n-vec")[0]["state"] == "known"
    assert knowledge.start_levels(db, lid) == {"alg": 1.0, "geo": 2.0}
    assert knowledge.timeline(db, lid)["geo"] == []
    assert knowledge.void(db, ["p-1"]) == ["idea-grid"]
    assert count(db, "jobs") == 0


def test_undo_and_deletion_make_no_model_calls(demo, monkeypatch):
    def no_model(*_a, **_k):
        raise AssertionError("a model was called")
    monkeypatch.setattr(providers, "run_with_fallback", no_model)
    world(demo)
    eid = evidence(demo, "c-lincomb", "q-reach", 1)
    actions.undo_answer(demo, None, {"conceptId": "c-lincomb", "itemId": "q-reach"})
    session.delete(demo, "s_a")
    bookstudy.delete(demo, "bk_1")
    actions.delete_goal(demo, None, {"id": "g-ai"})
    assert demo.one("SELECT voided FROM evidence WHERE id=?", (eid,)) is None  # the goal took it
    assert count(demo, "jobs") == 0


# ---------------------------------------------------------------- provenance (undo, delete)

def T(day):
    return f"2026-01-{day:02}T10:00:00+00:00"


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("DSC_WORKSPACE", str(tmp_path))  # actions.delete_goal writes a backup there
    d = DB(tmp_path / "study.db")
    seed_demo(d)
    graph.sync(d)
    return d


def node(db, nid):
    db.x("INSERT INTO nodes(id, title, created_at, origin) VALUES(?, ?, ?, 'session')", (nid, nid, T(1)))


def ev(db, nid, state, source, ref, day, **kw):
    if state == "gap":
        kw.setdefault("gap_depth", "small")
    return knowledge.record(db, nid, state, source, ref, ts=T(day), **kw)


def evidence(db, cid, item, day=1):
    return db.x("INSERT INTO evidence(ts, concept_id, item_id, kind, correct) VALUES(?,?,?,'practice',1)", (T(day), cid, item))


def grading(db, cid, item):
    return db.x("INSERT INTO gradings(ts, concept_id, item_id, answer, status, score) VALUES(?,?,?,'x','graded',0.9)",
                (T(1), cid, item))


def session_answer(db, sid, nid, book_part=None):
    if not db.one("SELECT 1 FROM sessions WHERE id=?", (sid,)):
        db.x("""INSERT INTO sessions(id, topic, title, status, created_at, updated_at, book_part)
                VALUES(?, 'T', 'T', 'done', ?, ?, ?)""", (sid, T(1), T(1), book_part))
        db.x("INSERT INTO session_nodes(session_id, node_id, created) VALUES(?, ?, 0)", (sid, nid))
    item = db.x("INSERT INTO session_items(session_id, idea_key, phase, item, created_at) VALUES(?, 'k', 'check', '{}', ?)",
                (sid, T(1)))
    return item, evidence(db, nid, f"{sid}-{item}")


def world(db, book_version=2):
    """Three owners with disjoint ideas: session s_a (n-s*), the demo goal g-ai (c-*, n-g*), book bk_1 (n-b*, c-bk)."""
    for n in ("n-sa", "n-sb", "n-sc", "n-gs", "n-gf", "n-ba", "n-bb", "n-bc", "n-bd"):
        node(db, n)
    # session s_a: an id SQL LIKE misreads; "sXa" matches the pattern "s_a-%" but is another session
    item, e = session_answer(db, "s_a", "n-sa")
    _, e2 = session_answer(db, "sXa", "n-sb")
    g = grading(db, "n-sa", f"s_a-{item}")
    ev(db, "n-sa", "known", "practice", "p-sa", 1, confidence=0.5)
    ev(db, "n-sa", "gap", "lesson_check", f"answer:{e}", 2)
    ev(db, "n-sa", "known", "explain_back", f"grading:{g}", 3)
    ev(db, "n-sb", "known", "practice", f"answer:{e2}", 4)
    ev(db, "n-sb", "gap", "practice", f"session_answer:{item}", 5)
    ev(db, "n-sc", "known", "practice", "climb:s", 6, parent_ref="session:s_a")
    # the demo goal g-ai
    e3 = evidence(db, "c-vectors", "q-ops")
    g3 = grading(db, "c-vectors", "e-ops")
    ev(db, "c-vectors", "known", "lesson_check", f"answer:{e3}", 2)
    ev(db, "n-gs", "known", "practice", "p-gs", 1)
    ev(db, "n-gs", "gap", "explain_back", f"grading:{g3}", 2)
    ev(db, "c-span", "known", "lesson_check", "lesson:c-span", 3)
    ev(db, "n-gf", "known", "practice", "climb:g", 4, parent_ref="goal:g-ai")
    # book bk_1 (version 2: lessons in a hidden goal; both versions can link study sessions)
    gid = None
    if book_version == 2:
        gid = "g-bk"
        db.x("INSERT INTO goals(id, title, created_at, kind) VALUES('g-bk', 'Book', ?, 'bookstudy')", (T(1),))
        db.x("INSERT INTO tracks(id, goal_id, ord, title) VALUES('t-bk', 'g-bk', 0, 'T')")
        db.x("INSERT INTO modules(id, track_id, ord, title) VALUES('m-bk', 't-bk', 0, 'M')")
        db.x("INSERT INTO concepts(id, module_id, ord, title, objective) VALUES('c-bk', 'm-bk', 0, 'Bk', 'An idea.')")
        graph.sync(db)
        ev(db, "c-bk", "known", "lesson_check", "lesson:c-bk", 1)
    db.x("""INSERT INTO books(id, source_id, title, status, created_at, updated_at, goal_id, version)
            VALUES('bk_1', 'src-1', 'B', 'ready', ?, ?, ?, ?)""", (T(1), T(1), gid, book_version))
    part = "INSERT INTO book_parts(book_id, ord, chapter, chapter_title, title, page_from, page_to, session_id) VALUES('bk_1', ?, 1, 'C', 'P', 1, 2, ?)"
    db.x(part, (0, "s-b1"))
    p2 = db.x(part, (1, None))
    item, e = session_answer(db, "s-b1", "n-ba")
    item2, _ = session_answer(db, "s-b2", "n-ba", book_part=p2)
    g = grading(db, "n-ba", f"s-b1-{item}")
    _, e4 = session_answer(db, "s-free", "n-bd")
    ev(db, "n-ba", "known", "practice", "p-ba", 1)
    ev(db, "n-ba", "gap", "lesson_check", f"answer:{e}", 2)
    ev(db, "n-bb", "known", "explain_back", f"grading:{g}", 3)
    ev(db, "n-bb", "gap", "practice", f"session_answer:{item2}", 4)
    ev(db, "n-bc", "known", "practice", "bookstudy:bk_1", 5)
    ev(db, "n-bd", "known", "practice", f"answer:{e4}", 6)


def raw(db):
    """The stored profile (not refreshed): node -> (state, supported_at, source)."""
    return {r["node_id"]: (r["state"], r["supported_at"], r["source"]) for r in db.q("SELECT * FROM knowledge_profile")}


def same_as_full_rebuild(db):
    stored = db.q("SELECT * FROM knowledge_profile ORDER BY node_id")
    db.x("DELETE FROM knowledge_profile")
    knowledge.rebuild(db)
    return db.q("SELECT * FROM knowledge_profile ORDER BY node_id") == stored


def test_void_matches_exact_and_parent_refs_never_a_pattern(db):
    node(db, "n-b")
    ev(db, "n-vec", "known", "practice", "climb:a%b", 1)
    ev(db, "n-vec", "gap", "practice", "climb:a_b", 2)
    ev(db, "n-b", "known", "practice", "climb:aXb", 3, parent_ref="goal:g_1")
    ev(db, "n-b", "gap", "practice", "climb:z", 4, parent_ref="goal:gX1")
    assert knowledge.void(db, ["climb:a_b"]) == ["n-vec"]
    assert raw(db)["n-vec"] == ("known", T(1), "practice")
    assert knowledge.void(db, ["goal:g_1", "goal:g_1", "absent:1"]) == ["n-b"]
    assert raw(db)["n-b"] == ("gap", T(4), "practice")
    assert [e["voided"] for e in db.q("SELECT voided FROM knowledge_events ORDER BY id")] == [0, 1, 1, 0]
    changes = db.conn.total_changes
    assert knowledge.void(db, ["climb:a_b", "goal:g_1"]) == [] and knowledge.void(db, []) == []
    assert db.conn.total_changes == changes


@pytest.mark.parametrize("parent", ["", "goal", "goal:", "nope:1", 5])
def test_invalid_parent_refs_are_rejected_without_writes(db, parent):
    with pytest.raises(ValueError):
        knowledge.record(db, "n-vec", "known", "practice", "p-1", parent_ref=parent)
    assert count(db, "knowledge_events") == 0


def test_a_climb_with_an_owner_is_voided_with_its_owner(db):
    lid = knowledge.save_ladder(db, ladder())
    st = run(climb.start(4, {"alg": 1, "geo": 2}), climb_bank(), *ask("alg", "q-vec", TRUSTED))
    out = knowledge.record_climb(db, lid, st, "climb:1", parent_ref="goal:g-1")
    assert [(e["node_id"], e["source_ref"], e["parent_ref"]) for e in out] == [("n-vec", "climb:1", "goal:g-1")]
    assert knowledge.record_climb(db, lid, st, "climb:1", parent_ref="goal:g-1") == out
    assert knowledge.void(db, ["goal:g-1"]) == ["n-vec"]
    assert prof(db, "n-vec") is None and count(db, "knowledge_events") == 1


def test_the_parent_ref_is_part_of_the_profile_fingerprint(db):
    ev(db, "n-vec", "known", "practice", "climb:1", 1)
    before = db.one("SELECT fingerprint FROM knowledge_profile")["fingerprint"]
    db.x("UPDATE knowledge_events SET parent_ref='goal:g-1'")
    knowledge.rebuild(db)
    assert db.one("SELECT fingerprint FROM knowledge_profile")["fingerprint"] != before


def test_undo_voids_the_answer_and_its_grading_and_restores_the_profile(demo):
    e1 = evidence(demo, "c-vectors", "e-ops", 1)
    ev(demo, "c-vectors", "known", "practice", f"answer:{e1}", 1, confidence=0.8)
    e2 = evidence(demo, "c-vectors", "e-ops", 2)
    g = grading(demo, "c-vectors", "e-ops")
    ev(demo, "c-vectors", "gap", "lesson_check", f"answer:{e2}", 2)
    ev(demo, "c-vectors", "known", "explain_back", f"grading:{g}", 3)
    ev(demo, "c-span", "known", "practice", "answer:999", 4)
    span = demo.one("SELECT * FROM knowledge_profile WHERE node_id='c-span'")
    actions.undo_answer(demo, None, {"conceptId": "c-vectors", "itemId": "e-ops"})
    assert raw(demo)["c-vectors"] == ("known", T(1), "practice")
    assert demo.one("SELECT confidence FROM knowledge_profile WHERE node_id='c-vectors'")["confidence"] == 0.8
    assert demo.one("SELECT * FROM knowledge_profile WHERE node_id='c-span'") == span
    assert [e["voided"] for e in demo.q("SELECT voided FROM knowledge_events ORDER BY id")] == [0, 1, 1, 0]
    assert [e["voided"] for e in demo.q("SELECT voided FROM evidence ORDER BY id")] == [0, 1]
    assert same_as_full_rebuild(demo)


SESSION_NODES, GOAL_NODES, BOOK_NODES = ("n-sa", "n-sb", "n-sc"), ("c-vectors", "c-span", "n-gs", "n-gf"), \
    ("n-ba", "n-bb", "n-bc", "n-bd", "c-bk")


def others(db, mine):
    """The stored profile rows of every idea outside ``mine``."""
    return {r["node_id"]: r for r in db.q("SELECT * FROM knowledge_profile") if r["node_id"] not in mine}


def test_deleting_a_session_voids_only_its_events(demo):
    world(demo)
    rest, events = others(demo, SESSION_NODES), count(demo, "knowledge_events")
    session.delete(demo, "s_a")
    mine = {k: v for k, v in raw(demo).items() if k in SESSION_NODES}
    assert mine == {"n-sa": ("known", T(1), "practice"), "n-sb": ("known", T(4), "practice")}
    assert others(demo, SESSION_NODES) == rest
    assert count(demo, "knowledge_events") == events
    assert demo.one("SELECT COUNT(*) AS n FROM evidence WHERE item_id LIKE 'sXa-%'")["n"] == 1  # the other session's
    assert not demo.one("SELECT 1 FROM evidence WHERE item_id LIKE 's\\_a-%' ESCAPE '\\'")
    assert same_as_full_rebuild(demo)


@pytest.mark.parametrize("delete", [lambda d: seed.delete_goal(d, "g-ai"),
                                    lambda d: actions.delete_goal(d, None, {"id": "g-ai"})])
def test_deleting_a_goal_voids_only_its_events(demo, delete):
    world(demo)
    rest, events = others(demo, GOAL_NODES), count(demo, "knowledge_events")
    delete(demo)
    assert {k: v for k, v in raw(demo).items() if k in GOAL_NODES} == {"n-gs": ("known", T(1), "practice")}
    assert others(demo, GOAL_NODES) == rest
    assert count(demo, "knowledge_events") == events
    assert not demo.one("SELECT 1 FROM goals WHERE id='g-ai'")
    assert same_as_full_rebuild(demo)


@pytest.mark.parametrize("version", [1, 2])
def test_deleting_a_book_voids_its_events_and_keeps_its_sessions(demo, version):
    world(demo, book_version=version)
    rest, events = others(demo, BOOK_NODES), count(demo, "knowledge_events")
    kept = {t: demo.q(f"SELECT * FROM {t} WHERE {c} IN ('s-b1', 's-b2') ORDER BY 1")
            for t, c in (("sessions", "id"), ("session_items", "session_id"), ("session_nodes", "session_id"))}
    kept_evidence = demo.q("SELECT * FROM evidence WHERE item_id LIKE 's-b%' ORDER BY id")
    bookstudy.delete(demo, "bk_1")
    mine = {k: v for k, v in raw(demo).items() if k in BOOK_NODES}
    assert mine == {"n-ba": ("known", T(1), "practice"), "n-bd": ("known", T(6), "practice")}
    assert others(demo, BOOK_NODES) == rest
    assert count(demo, "knowledge_events") == events
    for t, c in (("sessions", "id"), ("session_items", "session_id"), ("session_nodes", "session_id")):
        assert demo.q(f"SELECT * FROM {t} WHERE {c} IN ('s-b1', 's-b2') ORDER BY 1") == kept[t]
    assert len(kept["sessions"]) == 2 and len(kept_evidence) == 2
    assert demo.q("SELECT * FROM evidence WHERE item_id LIKE 's-b%' ORDER BY id") == kept_evidence
    assert not demo.one("SELECT 1 FROM books") and not demo.one("SELECT 1 FROM goals WHERE id='g-bk'")
    assert same_as_full_rebuild(demo)


SNAPSHOT = ("knowledge_events", "knowledge_profile", "sessions", "session_items", "session_nodes", "evidence", "gradings",
            "goals", "concepts", "books", "book_parts", "nodes", "meta")


def snap(db):
    return {t: db.q(f"SELECT * FROM {t} ORDER BY rowid") for t in SNAPSHOT}


@pytest.mark.parametrize("table,delete", [
    ("sessions", lambda d: session.delete(d, "s_a")),
    ("goals", lambda d: seed.delete_goal(d, "g-ai")),
    ("goals", lambda d: bookstudy.delete(d, "bk_1")),   # the hidden goal, after the book's events were voided
    ("books", lambda d: bookstudy.delete(d, "bk_1"))])  # the book cleanup, after its hidden goal went
def test_a_failure_inside_a_delete_changes_nothing(demo, table, delete):
    world(demo)
    before = snap(demo)
    demo.x(f"CREATE TRIGGER boom BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.DatabaseError):
        delete(demo)
    assert snap(demo) == before


def legacy_world(db, elsewhere):
    """Goal g-1 is the only support of c-a, lesson c-l, its inherited step pn-c-l-k0 and n-link (the idea c-l's checks
    map to). The shared idea n-shared keeps support elsewhere: a lesson of goal g-2, or its own evidence."""
    for gid in ("g-1", "g-2"):
        db.x("INSERT INTO goals(id, title, created_at) VALUES(?, ?, ?)", (gid, gid, T(1)))
        db.x("INSERT INTO tracks(id, goal_id, ord, title) VALUES(?, ?, 0, 'T')", (f"t-{gid}", gid))
        db.x("INSERT INTO modules(id, track_id, ord, title) VALUES(?, ?, 0, 'M')", (f"m-{gid[-1]}", f"t-{gid}"))
    node(db, "n-shared")
    node(db, "n-link")
    concept(db, "c-a")
    learned(db, "c-a")
    concept(db, "c-s1")
    graph.attach(db, "c-s1", "n-shared")
    learned(db, "c-s1")
    if elsewhere == "goal":
        db.x("INSERT INTO concepts(id, module_id, ord, title, objective) VALUES('c-s2', 'm-2', 0, 'S2', 'An idea.')")
        graph.attach(db, "c-s2", "n-shared")
        learned(db, "c-s2", day=20)
    else:
        for i in range(4):
            answer(db, "n-shared", f"d{i}", f"2026-02-{i + 1:02}T10:00:00+00:00")
    concept(db, "c-l")
    db.x("INSERT INTO cards(concept_id, version, body, fact_check, checked_at) VALUES('c-l', 1, ?, '', ?)",
         (dumps({"sections": [{"id": f"s-{i}", "check": {"id": f"q{i}"}} for i in range(4)]}), T(1)))
    db.x("INSERT INTO nodes(id, title, created_at, origin, kind) VALUES('pn-c-l-k0', 'Step', ?, 'plan', 'step')", (T(1),))
    db.x("INSERT INTO plan_nodes(concept_id, node_key, node_id, section_id, ord) VALUES('c-l', 'k0', 'pn-c-l-k0', 's-x', 0)")
    for i in range(4):  # a step the plan linked to n-link: each check counts on n-link
        db.x("INSERT INTO plan_nodes(concept_id, node_key, node_id, section_id, ord, own) VALUES('c-l', ?, 'n-link', ?, ?, 0)",
             (f"m{i}", f"s-{i}", i + 1))
    learned(db, "c-l", day=10)
    knowledge.backfill_legacy(db)
    assert set(legacy(db)) == {"c-a", "n-shared", "c-l", "pn-c-l-k0", "n-link"}


@pytest.mark.parametrize("elsewhere", ["goal", "direct"])
def test_goal_deletion_voids_unsupported_legacy_knowledge(db, elsewhere):
    legacy_world(db, elsewhere)
    seed.delete_goal(db, "g-1")
    assert {e["node_id"]: e["voided"] for e in db.q("SELECT * FROM knowledge_events WHERE source='legacy'")} == {
        "c-a": 1, "c-l": 1, "pn-c-l-k0": 1, "n-link": 1, "n-shared": 0}
    assert set(raw(db)) == {"n-shared"}
    assert same_as_full_rebuild(db)


@pytest.mark.parametrize("passing,voided,kept", [(4, 0, True), (3, 0, False), (0, 4, False)])
def test_goal_deletion_preserves_independently_supported_legacy_step(db, passing, voided, kept):
    """A mapped step of lesson c-l (goal g-1) has practice answers on its own node. Deleting the goal removes the
    step's node (graph sync); four passing answers still make it learned, three or voided ones do not."""
    db.x("INSERT INTO goals(id, title, created_at) VALUES('g-1', 'g-1', ?)", (T(1),))
    db.x("INSERT INTO tracks(id, goal_id, ord, title) VALUES('t-g-1', 'g-1', 0, 'T')")
    db.x("INSERT INTO modules(id, track_id, ord, title) VALUES('m-1', 't-g-1', 0, 'M')")
    concept(db, "c-l")
    db.x("INSERT INTO cards(concept_id, version, body, fact_check, checked_at) VALUES('c-l', 1, ?, '', ?)",
         (dumps({"steps": True, "sections": [{"id": f"s-{i}", "check": {"id": f"q{i}"}} for i in range(4)]}), T(1)))
    db.x("INSERT INTO plan_maps(concept_id, card_version) VALUES('c-l', 1)")
    db.x("INSERT INTO nodes(id, title, created_at, origin, kind) VALUES('pn-c-l-k0', 'Step', ?, 'plan', 'step')", (T(1),))
    db.x("INSERT INTO plan_nodes(concept_id, node_key, node_id, section_id, ord) VALUES('c-l', 'k0', 'pn-c-l-k0', 's-x', 0)")
    learned(db, "c-l", day=10)
    for i in range(passing + voided):
        answer(db, "pn-c-l-k0", f"p{i}", f"2026-02-{i + 1:02}T10:00:00+00:00", voided=int(i >= passing))
    knowledge.backfill_legacy(db)
    assert set(legacy(db)) == {"c-l", "pn-c-l-k0"}
    seed.delete_goal(db, "g-1")
    assert count(db, "evidence") == passing + voided
    assert not db.one("SELECT 1 FROM nodes WHERE id='pn-c-l-k0'")
    assert {e["node_id"]: e["voided"] for e in db.q("SELECT * FROM knowledge_events WHERE source='legacy'")} == {
        "c-l": 1, "pn-c-l-k0": 0 if kept else 1}
    assert same_as_full_rebuild(db)
    assert set(raw(db)) == ({"pn-c-l-k0"} if kept else set())
    if kept:
        assert raw(db)["pn-c-l-k0"][0] == "known"


def test_a_failure_after_voiding_legacy_knowledge_changes_nothing(db):
    legacy_world(db, "goal")
    before = snap(db)
    db.x("CREATE TRIGGER boom BEFORE DELETE ON nodes BEGIN SELECT RAISE(ABORT, 'boom'); END")  # graph.prune, after the void
    with pytest.raises(sqlite3.DatabaseError):
        seed.delete_goal(db, "g-1")
    assert snap(db) == before


def test_the_reset_action_clears_the_knowledge_tables_and_keeps_the_marker(tmp_path):
    path = tmp_path / "study.db"
    d = DB(path)
    seed_demo(d)
    lid = knowledge.save_ladder(d, ladder())
    knowledge.record(d, "n-vec", "known", "climb", "climb:1", ladder_id=lid, parent_ref="goal:g-ai")
    actions.reset(d, None, {})
    assert [count(d, t) for t in NEW_TABLES] == [0, 0, 0, 0]
    assert d.meta(knowledge.BACKFILLED) == "1"
    concept(d, "c-b")
    learned(d, "c-b")
    d.conn.close()
    d = DB(path)
    assert count(d, "knowledge_events") == 0


def test_a_workspace_from_before_parent_refs_gains_the_column(tmp_path):
    path = tmp_path / "old.db"
    d = DB(path)
    d.conn.execute("ALTER TABLE knowledge_events DROP COLUMN parent_ref")
    node(d, "n-vec")
    d.x("INSERT INTO knowledge_events(ts, node_id, state, source, source_ref) VALUES(?, 'n-vec', 'known', 'practice', 'p-old')",
        (T(1),))
    d.conn.close()
    d = DB(path)
    assert d.one("SELECT source_ref, parent_ref, voided FROM knowledge_events") == {
        "source_ref": "p-old", "parent_ref": None, "voided": 0}
    assert knowledge.void(d, ["p-old"]) == ["n-vec"]


# ---------------------------------------------------------------- start levels (the 60-day refresher)

TODAY = date(2026, 6, 1)


def steps(db, topic="Steps"):
    return knowledge.save_ladder(db, {"topic": topic, "topic_level": 4, "cap": 5, "rungs": [
        {"id": f"idea-{k}", "title": k, "statement": "", "level": lv, "branch": br, "prereqs": []}
        for k, lv, br in (("a1", 1, "alg"), ("a15", 1.5, "alg"), ("a35", 3.5, "alg"), ("a4", 4, "alg"),
                          ("a4b", 4, "alg"), ("g2", 2, "geo"))]})


def known(db, lid, idea, ts, **kw):
    return knowledge.record(db, f"idea-{idea}", "known", "climb", f"climb:{idea}-{ts}", ladder_id=lid, ts=ts, **kw)


@pytest.mark.parametrize("ideas,want", [
    ([], {"alg": 1.0, "geo": 1.0}),
    ([("a4", "2026-05-22T10:00:00+00:00")], {"alg": 4.0, "geo": 1.0}),        # 10 days
    ([("a4", "2026-04-02T10:00:00+00:00")], {"alg": 4.0, "geo": 1.0}),        # exactly 60 days: no drop
    ([("a4", "2026-04-01T10:00:00+00:00")], {"alg": 3.0, "geo": 1.0}),        # 61 days
    ([("a15", "2026-03-03T10:00:00+00:00")], {"alg": 1.0, "geo": 1.0}),       # 90 days: 0.5, never below 1
    ([("a35", "2026-03-03T10:00:00+00:00")], {"alg": 2.5, "geo": 1.0}),       # 90 days: fractions stay
    ([("a4", "2026-04-01T10:00:00+00:00"), ("g2", "2026-05-31T10:00:00+00:00")], {"alg": 3.0, "geo": 2.0}),
    ([("a4", "2026-03-03T10:00:00+00:00"), ("a4b", "2026-05-22T10:00:00+00:00")], {"alg": 4.0, "geo": 1.0}),  # tie
    ([("a4", "2026-03-03T10:00:00+00:00"), ("a1", "2026-05-31T10:00:00+00:00")], {"alg": 3.0, "geo": 1.0}),
    ([("a4", "2026-04-02T00:30:00+02:00")], {"alg": 3.0, "geo": 1.0}),        # 2026-04-01 22:30 UTC: 61 days
    ([("a4", "2026-04-01T23:30:00-02:00")], {"alg": 4.0, "geo": 1.0}),        # 2026-04-02 01:30 UTC: 60 days
    ([("a4", "2026-06-20T10:00:00+00:00")], {"alg": 4.0, "geo": 1.0})])       # a future date: no drop
def test_start_levels(db, ideas, want):
    lid = steps(db)
    for idea, ts in ideas:
        known(db, lid, idea, ts)
    assert knowledge.start_levels(db, lid, TODAY) == want


def test_a_level_known_only_on_another_ladder_starts_at_1_here(db):
    a, b = two_ladders(db)
    knowledge.record(db, "n-x", "known", "climb", "climb:1", ladder_id=b, ts="2026-05-31T10:00:00+00:00")
    c = knowledge.save_ladder(db, {"topic": "C", "topic_level": 4, "cap": 5, "rungs": [
        {"id": "n-z", "title": "Z", "statement": "", "level": 2, "branch": "alg", "prereqs": []}]})
    assert knowledge.start_levels(db, b, TODAY) == {"alg": 5.0, "geo": 1.0}
    assert knowledge.start_levels(db, c, TODAY) == {"alg": 1.0}
    assert knowledge.start_levels(db, a, TODAY) == {"alg": 3.0}  # the same idea, at its level on this ladder


def test_a_gap_on_the_highest_rung_starts_from_the_highest_known_one(db):
    lid = steps(db)
    known(db, lid, "a35", "2026-05-22T10:00:00+00:00")
    knowledge.record(db, "idea-a4", "gap", "climb", "climb:g", ladder_id=lid, gap_depth="small",
                     ts="2026-05-23T10:00:00+00:00")
    assert knowledge.start_levels(db, lid, TODAY)["alg"] == 3.5


def test_hints_retries_and_feedback_do_not_refresh_the_start(db):
    lid = steps(db)
    known(db, lid, "a4", "2026-04-01T10:00:00+00:00")
    for source in ("climb", "lesson_check", "explain_back"):
        assert knowledge.record(db, "idea-a4", "known", source, f"guided:{source}", ladder_id=lid,
                                ts="2026-05-31T10:00:00+00:00", independent=False) is None
    assert prof(db, "idea-a4")["supported_at"] == "2026-04-01T10:00:00+00:00"
    assert knowledge.start_levels(db, lid, TODAY) == {"alg": 3.0, "geo": 1.0}


def test_start_levels_default_to_today_in_utc(db):
    lid = steps(db)
    knowledge.record(db, "idea-a4", "known", "climb", "climb:now", ladder_id=lid)
    assert knowledge.start_levels(db, lid) == {"alg": 4.0, "geo": 1.0}


def test_start_levels_of_an_unknown_ladder_are_rejected(db):
    with pytest.raises(ValueError):
        knowledge.start_levels(db, "ladder-none", TODAY)


# ---------------------------------------------------------------- timeline

def test_timeline_has_climb_and_check_points_per_branch_oldest_first(db):
    lid, other = steps(db), steps(db, topic="Other")
    rec_ = knowledge.record
    rec_(db, "idea-a4", "known", "climb", "c-3", ladder_id=lid, ts="2026-03-01T10:00:00+00:00")
    rec_(db, "idea-a1", "gap", "lesson_check", "k-1", ladder_id=lid, gap_depth="small", ts="2026-01-01T12:00:00+02:00")
    rec_(db, "idea-a35", "uncertain", "climb", "c-2", ladder_id=lid, ts="2026-02-01T10:00:00+00:00")
    rec_(db, "idea-a15", "known", "climb", "c-2b", ladder_id=lid, ts="2026-02-01T10:00:00+00:00")  # same time
    rec_(db, "idea-a4b", "known", "climb", "c-v", ladder_id=lid, ts="2026-02-15T10:00:00+00:00")
    knowledge.void(db, ["c-v"])
    rec_(db, "idea-g2", "known", "practice", "p-1", ladder_id=lid, ts="2026-02-10T10:00:00+00:00")
    rec_(db, "idea-g2", "known", "explain_back", "x-1", ladder_id=lid, ts="2026-02-11T10:00:00+00:00")
    rec_(db, "idea-g2", "known", "lesson_check", "k-2", ts="2026-02-12T10:00:00+00:00")  # no ladder
    rec_(db, "idea-a1", "known", "climb", "c-o", ladder_id=other, ts="2026-02-20T10:00:00+00:00")
    assert knowledge.timeline(db, lid) == {
        "alg": [("2026-01-01T10:00:00+00:00", 1.0), ("2026-02-01T10:00:00+00:00", 3.5),
                ("2026-02-01T10:00:00+00:00", 1.5), ("2026-03-01T10:00:00+00:00", 4.0)],
        "geo": []}
    assert knowledge.timeline(db, other) == {"alg": [("2026-02-20T10:00:00+00:00", 1.0)], "geo": []}
    assert [e["voided"] for e in knowledge.history(db, "idea-a4b")] == [1]  # the audit keeps it
    with pytest.raises(ValueError):
        knowledge.timeline(db, "ladder-none")
