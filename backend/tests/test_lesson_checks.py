"""Lesson checks (SPEC §57): two questions per key part, explicit part and lesson completion."""

import json
import re

import pytest

from dsc import actions, knowledge, lesson_checks, state
from dsc.jobs import Jobs

CID = "c-vectors"
KP = [{"id": "kp-add", "title": "Vector addition", "what": ["Adds each coordinate on its own"],
       "for": ["Combines two displacements into one"]},
      {"id": "kp-scale", "title": "Scaling", "what": ["Multiplies each coordinate by one number"],
       "for": ["Stretches a displacement"]}]


def grader(call):
    q = "for" if "What is it for?" in call.prompt else "what"
    m = re.search(r"score=([0-9.]+)", call.prompt)
    return {"score": float(m.group(1)) if m else 0, "feedback": f"feedback {q}", "missing": [f"missing {q}"],
            "followup": f"followup {q}"}


def new_version(db, parts=KP, minutes=20, sections=None):
    row = db.one("SELECT * FROM cards WHERE concept_id=? ORDER BY version DESC LIMIT 1", (CID,))
    body = json.loads(row["body"])
    body["keyParts"] = parts
    if sections is not None:
        body["sections"] = body["sections"][:sections]
    v = row["version"] + 1
    db.x("INSERT INTO cards(concept_id, version, body, fact_check, checked_at) VALUES(?,?,?,?,?)",
         (CID, v, json.dumps(body), row["fact_check"], row["checked_at"]))
    db.x("UPDATE concepts SET minutes=? WHERE id=?", (minutes, CID))
    return v


def attempt(db, jobs, v, what, for_):
    c = lesson_checks.start_attempt(db, CID, v)
    actions.dispatch(db, jobs, {"type": "explain", "conceptId": CID, "lessonVersion": v, "checkId": c["id"],
                                "answers": {"what": f"my answer here score={what} ok", "for": f"my answer here score={for_} ok"}})
    return db.one("SELECT * FROM lesson_checks WHERE id=?", (c["id"],))


def lc_events(db):
    return db.q("SELECT * FROM knowledge_events WHERE source='lesson_check' AND voided=0 ORDER BY id")


# ---------------------------------------------------------------- the pass rule

GRADES = [0, 0.5, 1, None]


@pytest.mark.parametrize("what", GRADES)
@pytest.mark.parametrize("for_", GRADES)
def test_part_passes_only_on_one_one_or_one_and_a_half(what, for_):
    assert lesson_checks.part_passes(what, for_) == ((what, for_) in {(1, 1), (1, 0.5), (0.5, 1)})


# ---------------------------------------------------------------- key parts

SECS = {"sections": [{"id": "s1", "heading": "One"}, {"id": "s2", "heading": "Two"}]}
ONE = {"sections": [{"id": "s1", "heading": "One"}],
       "keyParts": [{"id": "kp-x", "title": "Core", "what": ["w"], "for": ["f"]}]}


@pytest.mark.parametrize("minutes,n", [(None, 2), (5, 2), (19, 2), (20, 2)])
def test_two_section_lesson_is_long_at_any_reading_time(minutes, n):
    assert len(lesson_checks.choose_key_parts(SECS, minutes)) == n


@pytest.mark.parametrize("minutes,n", [(None, 1), (19, 1), (20, 2), (60, 2)])
def test_one_section_lesson_is_long_from_twenty_minutes(minutes, n):
    assert len(lesson_checks.choose_key_parts(ONE, minutes)) == n


def test_one_section_lesson_asks_its_section_when_short_and_is_rejected_when_long_with_one_candidate():
    card = {"sections": [{"id": "s1", "heading": "One"}]}
    assert [p["id"] for p in lesson_checks.choose_key_parts(card, 19)] == ["sec-s1"]
    with pytest.raises(lesson_checks.CheckError):
        lesson_checks.choose_key_parts(card, 20)


def test_marked_idea_comes_first_and_its_section_is_not_asked_again():
    card = {**SECS, "keyParts": [{"title": "Core", "sectionId": "s1", "what": ["w"], "for": ["f"]}]}
    parts = lesson_checks.choose_key_parts(card, 20)
    assert [p["title"] for p in parts] == ["Core", "Two"]
    assert parts[0]["what"] == ["w"] and parts[0]["for"] == ["f"]
    assert parts[1]["what"] != parts[1]["for"]  # each question has its own criteria


def test_no_candidates_or_too_few_combined_candidates_are_rejected():
    with pytest.raises(lesson_checks.CheckError):
        lesson_checks.choose_key_parts({"sections": []}, 20)
    card = {"sections": [{"id": "s1", "heading": "Core"}, {"id": "s2", "heading": "Core"}],
            "keyParts": [{"title": "Core", "what": ["w"], "for": ["f"]}]}
    with pytest.raises(lesson_checks.CheckError):
        lesson_checks.choose_key_parts(card, 20)


# ---------------------------------------------------------------- attempts, grading, completion

def test_two_passing_parts_complete_the_lesson_with_knowledge_and_one_evidence_row(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    before = db.one("SELECT COUNT(*) AS n FROM evidence WHERE concept_id=? AND voided=0", (CID,))["n"]
    first = attempt(db, jobs, v, 1, 0.5)
    assert first["status"] == "passed" and first["part_id"] == "kp-add"
    assert not lesson_checks.view(db, CID, v)["complete"]
    second = attempt(db, jobs, v, 0.5, 1)
    assert second["status"] == "passed" and second["part_id"] == "kp-scale"
    view = lesson_checks.view(db, CID, v)
    assert view["complete"] and view["nextPart"] is None and view["needsRecovery"] is None
    ev = lc_events(db)
    gids = [g["id"] for g in db.q("SELECT id FROM gradings WHERE check_id IN (?, ?) ORDER BY id", (first["id"], second["id"]))]
    assert [e["source_ref"] for e in ev] == [f"grading:{g}" for g in gids]
    assert {e["parent_ref"] for e in ev} == {f"lesson:{CID}"} and {e["state"] for e in ev} == {"known"}
    assert [e["node_id"] for e in ev] == [first["node_id"]] * 2 + [second["node_id"]] * 2
    rows = db.q("SELECT * FROM evidence WHERE concept_id=? AND voided=0", (CID,))
    assert len(rows) == before + 1 and rows[-1]["score"] == 1


def test_grader_is_called_once_per_question_with_its_own_answer_and_rubric(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    n = len(runner.calls)
    c = attempt(db, jobs, v, 1, 0)
    calls = [call.prompt for role, call in runner.calls[n:] if role == "Grading"]
    assert len(calls) == 2
    assert "What is it? Vector addition" in calls[0] and "Adds each coordinate on its own" in calls[0]
    assert "Combines two displacements" not in calls[0] and "score=1 " in calls[0]
    assert "What is it for? Vector addition" in calls[1] and "Combines two displacements" in calls[1]
    assert "Adds each coordinate on its own" not in calls[1] and "score=0 " in calls[1]
    gs = {g["question"]: g for g in db.q("SELECT * FROM gradings WHERE check_id=?", (c["id"],))}
    assert (gs["what"]["feedback"], json.loads(gs["what"]["missing"])) == ("feedback what", ["missing what"])
    assert (gs["for"]["feedback"], json.loads(gs["for"]["missing"])) == ("feedback for", ["missing for"])


def test_failed_part_writes_small_gaps_and_the_next_attempt_asks_another_part(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    c = attempt(db, jobs, v, 0.5, 0.5)
    assert c["status"] == "failed"
    assert [(e["state"], e["gap_depth"]) for e in lc_events(db)] == [("gap", "small")] * 2
    assert knowledge.profile(db, [c["node_id"]])[0]["gap_depth"] == "small"
    assert lesson_checks.view(db, CID, v)["nextPart"] == "kp-scale"
    nxt = attempt(db, jobs, v, 1, 1)  # failure then a pass on the remaining part
    assert nxt["part_id"] == "kp-scale" and nxt["status"] == "passed"
    view = lesson_checks.view(db, CID, v)
    assert not view["complete"] and view["needsRecovery"] == "kp-add"
    assert db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "needs_recovery"
    with pytest.raises(lesson_checks.CheckError):
        lesson_checks.start_attempt(db, CID, v)


def test_short_lesson_has_one_part_and_a_failure_needs_recovery(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db, KP[:1], minutes=5, sections=1)
    c = attempt(db, jobs, v, 1, 0)
    view = lesson_checks.view(db, CID, v)
    assert [p["id"] for p in view["parts"]] == ["kp-add"]
    assert view["needsRecovery"] == "kp-add" and not view["complete"]
    assert db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "needs_recovery"


def test_repeated_submission_and_mismatched_lesson_are_rejected(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    c = attempt(db, jobs, v, 1, 1)
    again = {"type": "explain", "conceptId": CID, "lessonVersion": v, "checkId": c["id"],
             "answers": {"what": "another long answer here", "for": "another long answer here"}}
    with pytest.raises(actions.ActionError):
        actions.dispatch(db, jobs, again)
    with pytest.raises(actions.ActionError):
        actions.dispatch(db, jobs, {**again, "lessonVersion": v - 1})
    c2 = lesson_checks.start_attempt(db, CID, v)
    with pytest.raises(actions.ActionError):  # one answer alone is not accepted
        actions.dispatch(db, jobs, {**again, "checkId": c2["id"], "answers": {"what": "a long enough answer here"}})
    assert not db.q("SELECT 1 FROM gradings WHERE check_id=?", (c2["id"],))


def test_pending_grades_use_the_submitted_snapshot_after_the_card_changes(env, monkeypatch):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    queued = []
    monkeypatch.setattr(jobs, "enqueue", lambda kind, label, d: queued.append(d))
    c = attempt(db, jobs, v, 1, 1)
    new_version(db, [{"id": "kp-new", "title": "Other", "what": ["other what"], "for": ["other for"]}])
    for d in reversed(queued):  # reversed completion order
        Jobs.enqueue(jobs, "grade", "Grade explanation", d)
    prompts = [call.prompt for role, call in runner.calls if role == "Grading"]
    assert all("Other" not in p for p in prompts) and "Combines two displacements" in prompts[0]
    assert db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "passed"
    for d in queued:  # duplicate jobs change nothing
        Jobs.enqueue(jobs, "grade", "Grade explanation", d)
    assert len(lc_events(db)) == 2


def test_malformed_score_or_no_provider_leaves_the_pair_open_until_a_retry(env, monkeypatch):
    db, jobs, runner = env
    runner.responses["Grading"] = lambda call: {"score": 2, "feedback": "", "missing": [], "followup": ""}
    v = new_version(db)
    queued = []
    real = jobs.enqueue
    monkeypatch.setattr(jobs, "enqueue", lambda kind, label, d: (queued.append(d), real(kind, label, d)))
    c = attempt(db, jobs, v, 1, 1)
    assert {g["status"] for g in db.q("SELECT status FROM gradings WHERE check_id=?", (c["id"],))} == {"ungraded"}
    assert db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "pending"
    assert not lc_events(db)
    runner.responses["Grading"] = grader
    for d in queued:
        real("grade", "Grade explanation", d)
    assert db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "passed"


# ---------------------------------------------------------------- undo and lifecycle

def test_undo_restores_the_profile_and_voids_completion_evidence_only(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db, KP[:1], minutes=5, sections=1)
    node = lesson_checks.start_attempt(db, CID, v)["node_id"]
    knowledge.record(db, node, "uncertain", "practice", "answer:1")
    other = db.one("SELECT COUNT(*) AS n FROM evidence WHERE voided=0")["n"]
    c = attempt(db, jobs, v, 1, 1)
    assert knowledge.profile(db, [node])[0]["state"] == "known" and lesson_checks.view(db, CID, v)["complete"]
    lesson_checks.void_check(db, c["id"])
    assert knowledge.profile(db, [node])[0]["state"] == "uncertain"
    assert db.one("SELECT COUNT(*) AS n FROM evidence WHERE voided=0")["n"] == other
    assert not lesson_checks.view(db, CID, v)["complete"]


def test_undo_answer_action_undoes_a_pair_of_this_lesson_only(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db, KP[:1], minutes=5, sections=1)
    c = attempt(db, jobs, v, 1, 1)
    with pytest.raises(actions.ActionError):
        actions.dispatch(db, jobs, {"type": "undoAnswer", "conceptId": "c-other", "checkId": c["id"]})
    assert lesson_checks.view(db, CID, v)["complete"]
    actions.dispatch(db, jobs, {"type": "undoAnswer", "conceptId": CID, "checkId": c["id"]})
    assert not lesson_checks.view(db, CID, v)["complete"] and not lc_events(db)
    assert {g["status"] for g in db.q("SELECT status FROM gradings WHERE check_id=?", (c["id"],))} == {"voided"}


def test_late_jobs_and_fallback_cannot_revive_an_undone_pair(env, monkeypatch):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    queued = []
    monkeypatch.setattr(jobs, "enqueue", lambda kind, label, d: queued.append(d))
    c = attempt(db, jobs, v, 1, 1)
    lesson_checks.void_check(db, c["id"])
    Jobs.enqueue(jobs, "grade", "Grade explanation", queued[0])  # a late success
    runner.unavailable = True
    Jobs.enqueue(jobs, "grade", "Grade explanation", queued[1])  # a late fallback
    assert {g["status"] for g in db.q("SELECT status FROM gradings WHERE check_id=?", (c["id"],))} == {"voided"}
    assert not lc_events(db) and db.one("SELECT status FROM lesson_checks WHERE id=?", (c["id"],))["status"] == "pending"


def test_shared_node_practice_does_not_complete_a_lesson_part(env):
    db, jobs, runner = env
    v = new_version(db, KP[:1], minutes=5, sections=1)
    node = lesson_checks.start_attempt(db, CID, v)["node_id"]
    knowledge.record(db, node, "known", "practice", "answer:9", parent_ref="lesson:c-other")
    view = lesson_checks.view(db, CID, v)
    assert not view["complete"] and not view["parts"][0]["passed"]


def test_part_nodes_survive_unrelated_goal_deletion_and_have_no_concept_mapping(env):
    db, jobs, runner = env
    v = new_version(db)
    node = lesson_checks.start_attempt(db, CID, v)["node_id"]
    assert db.one("SELECT origin FROM nodes WHERE id=?", (node,))["origin"] == "lesson_check"
    assert not db.one("SELECT 1 FROM concept_nodes WHERE node_id=?", (node,))
    from dsc import graph
    graph.sync(db)
    assert db.one("SELECT 1 FROM nodes WHERE id=?", (node,))


# ---------------------------------------------------------------- legacy and public state

def test_old_card_keeps_the_single_explain_back(env):
    db, jobs, runner = env
    runner.responses["Grading"] = {"score": 1, "feedback": "ok", "missing": [], "followup": ""}
    actions.dispatch(db, jobs, {"type": "explain", "conceptId": CID, "itemId": "e-ops",
                                "answer": "Each axis is independent so the coordinates add on their own."})
    s = state.snapshot(db)
    assert s["gradings"][f"{CID}:e-ops"]["score"] == 1 and s["answers"][f"{CID}:e-ops"]["score"] == 1
    assert not db.q("SELECT 1 FROM lesson_checks") and s["lessonChecks"] == {}
    with pytest.raises(lesson_checks.CheckError):
        lesson_checks.start_attempt(db, CID, db.one("SELECT MAX(version) AS v FROM cards WHERE concept_id=?", (CID,))["v"])


def test_a_new_research_card_gets_the_check_and_a_reused_card_keeps_the_single_question(env):
    from test_graph import new_goal
    db, jobs, runner = env
    gid = new_goal(db, jobs, runner, same_as="c-vectors")
    mod = f"{gid}-t0-m0"
    body = {r["title"]: json.loads(r["body"]) for r in db.q(
        "SELECT c.title, k.body FROM concepts c JOIN cards k ON k.concept_id=c.id WHERE c.module_id=?", (mod,))}
    assert body["Rotations"]["keyParts"] == []
    assert not lesson_checks.enabled(body["Vectors (again)"])


def test_public_state_hides_rubrics_and_isolates_versions(env):
    db, jobs, runner = env
    runner.responses["Grading"] = grader
    v = new_version(db)
    attempt(db, jobs, v, 1, 1)
    s = state.snapshot(db)
    card = next(c for c in s["cards"] if c["conceptId"] == CID)
    assert card["keyParts"] == [{"id": "kp-add", "title": "Vector addition"}, {"id": "kp-scale", "title": "Scaling"}]
    text = json.dumps(s["lessonChecks"])
    assert "Adds each coordinate" not in text and "Combines two" not in text
    view = s["lessonChecks"][CID]
    assert view["lessonVersion"] == v and view["questions"] == {"what": "What is it?", "for": "What is it for?"}
    assert view["attempts"][0]["questions"]["what"]["question"] == "What is it? Vector addition"
    from dsc import lesson
    page = lesson.view(db, CID)
    assert page["lessonCheck"] == view and "Adds each coordinate" not in json.dumps(page["card"])
    v2 = new_version(db)
    assert state.snapshot(db)["lessonChecks"] == {}  # the new version has its own check, not started
    assert lesson_checks.view(db, CID, v)["attempts"]  # the old one keeps its attempts
    assert not db.q("SELECT 1 FROM lesson_checks WHERE lesson_version=?", (v2,))
