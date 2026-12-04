"""Ladder versions, knowledge events and the replayed profile (dsc.knowledge, SPEC §56)."""

import copy
import sqlite3

import pytest

from dsc import climb, graph, knowledge, providers
from dsc.db import DB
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
    assert count(db, "jobs") == 0
