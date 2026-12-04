"""Focus rules (SPEC, writing style): the prompts that write lesson text get them in every writing style, internal
prompts do not, and every lesson ends with a summary of 1 to 3 lines."""

import json

import pytest

from dsc import actions, formulas, jobs as jobs_mod, lesson, state

import test_session
from test_bookstudy import act, book, cards_reply, lessons, prose_reply as book_prose  # noqa: F401 - fixtures are used by name
from test_formula_lessons import FORM_A, card_reply, fx  # noqa: F401
from test_lesson_graph import planned  # noqa: F401
from test_lesson_steps import answer, step_reply, steps  # noqa: F401
from test_writer import CID, prose_reply

FOCUS = "Focus rules for lesson text"
RULES = {  # F1 to F7, one phrase each
    "outcome line": "what the learner can do after it",
    "numbered steps": "numbered steps",
    "one next action": "exactly one next action",
    "side topics in More": '"More"',
    "progress from given data": "Do not invent times",
    "short lists": "at most 5 items",
    "summary": "1 to 3 lines",
}
WRITERS = ("render", "lesson_step", "apply_feedback", "session_turn")
# How each lesson-writing prompt starts: every captured call that starts so must carry the rules, every other must not.
WRITER_STARTS = ("You write one learner's personal version", "You write ONE step of a lesson",
                 "You revise one learner's personal version", "You teach one idea in a Deep Study Center study session")
INTERNAL = ("book_cards", "session_extract", "grade", "practice_judge", "plan_lesson", "lesson_plan", "session_sketch",
            "research_module", "session_probe", "review_lesson", "lesson_assets", "fact_check", "tutor", "formula_lesson",
            "notation_lesson", "reason_review")


def writer_calls(runner) -> list[str]:
    """The lesson-writing prompts among the captured calls; every other call must be without the focus rules."""
    out = []
    for _, c in runner.calls:
        writes = c.prompt.startswith(WRITER_STARTS)
        assert (FOCUS in c.prompt) == writes, c.prompt[:80]
        if writes:
            out.append(c.prompt)
    return out


@pytest.mark.parametrize("style", ["ste", "plain"])
@pytest.mark.parametrize("name", WRITERS)
def test_lesson_writing_prompts_get_every_focus_rule_in_every_style(monkeypatch, name, style):
    monkeypatch.setitem(jobs_mod.STYLE, "writing", style)
    p = jobs_mod.prompt(name)
    assert p.count(FOCUS) == 1
    assert [r for r, phrase in RULES.items() if phrase not in p] == []
    assert "Summary" in p
    assert ("ASD-STE100" in p) == (style == "ste")  # the style rule stays a choice


@pytest.mark.parametrize("style", ["ste", "plain"])
@pytest.mark.parametrize("name", INTERNAL)
def test_internal_prompts_get_no_focus_rules(monkeypatch, name, style):
    monkeypatch.setitem(jobs_mod.STYLE, "writing", style)
    assert FOCUS not in jobs_mod.prompt(name)


def test_the_session_extractor_asks_for_a_short_recap_and_keeps_every_graph_record():
    p = jobs_mod.prompt("session_extract")
    assert FOCUS not in p and "1 to 3 lines" in p
    assert "`statements` and `links` have no item limit" in p


def test_a_step_gets_focus_in_its_body_and_only_the_last_step_closes_the_lesson():
    p = jobs_mod.prompt("lesson_step")
    assert "The focus rules apply only to `body`" in p
    assert "Only in the last step of the lesson" in p and "**Summary**" in p
    assert "does not count toward the word limit or the sentence limits" in p
    assert "Do not give away the answer of `predict`" in p
    assert "`check`: one multiple-choice question AFTER the step" in p and "`repair`: what the learner reads" in p


def test_feedback_keeps_the_learning_recap_apart_from_the_version_summary():
    p = jobs_mod.prompt("apply_feedback")
    assert "Do not change a section only to add the focus rules or a Summary" in p
    assert "The top-level `summary` field is different" in p


def test_a_normal_lesson_is_written_with_focus_and_planned_without(env):
    db, jobs, runner = env
    runner.responses["Renditions"] = prose_reply()
    lesson.open_lesson(db, jobs, CID)
    assert writer_calls(runner)
    assert any(r == "Lesson planner" for r, _ in runner.calls)  # the planner was asked, without the rules


@pytest.mark.parametrize("which", [0, -1])
def test_rewriting_one_section_keeps_the_summary_on_the_last_section_of_the_card(env, which):
    db, jobs, runner = env
    runner.responses["Renditions"] = prose_reply()
    lesson.open_lesson(db, jobs, CID)
    card, r = state.latest_card(db, CID), state.rendition_row(db, CID)
    first, last, sid = card["sections"][0]["id"], card["sections"][-1]["id"], card["sections"][which]["id"]
    n = len(runner.calls)
    jobs.enqueue("render", "Render lesson", {"concept_id": CID, "card_version": card["version"], "style": r["style"],
                                             "sections": [{"id": sid, "angle": r["section_angles"][sid]}]})
    p = runner.calls[n][1].prompt
    assert FOCUS in p and "Only the last section in the card" in p
    assert p.index(f'"id": "{first}"') < p.index(f'"id": "{last}"')  # the whole card, in order, shows which one is last
    assert f"\n- {sid} " in p


def test_a_step_lesson_writes_every_step_with_focus(steps):
    db, jobs, runner, cid = steps
    answer(db, jobs, cid, "s-scores")
    answer(db, jobs, cid, "s-weights")
    assert any("This step: 4 of 4" in p for p in step_reply.prompts)
    assert all(FOCUS in p for p in step_reply.prompts)
    writer_calls(runner)


def test_a_book_lesson_plans_its_cards_without_focus_and_writes_its_text_with_it(book):  # noqa: F811
    db, jobs, runner = book
    bid = act(db, jobs, type="studyBook", sourceId="src-1")["studyBooks"][0]["id"]
    att = lessons(db, bid)["Attention"]
    act(db, jobs, type="bookOpenLesson", conceptId=att["conceptId"])
    lesson.open_lesson(db, jobs, att["conceptId"], plan=False)
    assert cards_reply.prompts and FOCUS not in cards_reply.prompts[0]
    assert book_prose.prompts and FOCUS in book_prose.prompts[0]
    writer_calls(runner)


def test_a_formula_lesson_plans_its_card_without_focus_and_writes_its_text_with_it(fx):  # noqa: F811
    db, jobs, runner = fx
    actions.dispatch(db, jobs, {"type": "makeFormulaLesson", "conceptId": CID, "key": formulas.key(FORM_A)})
    assert card_reply.prompts and FOCUS not in card_reply.prompts[0]
    assert writer_calls(runner)


def test_a_session_teaches_with_focus_and_places_without(env):
    db, jobs, runner = env
    test_session._teaching(db, jobs, runner, {"vec": "known", "proj": None, "len": None, "cos": None})
    written = writer_calls(runner)
    assert any("Your task: **teach**" in p for p in written)


@pytest.mark.parametrize("summary, kept", [
    (["One line."], ["One line."]),
    (["A.", "B.", "C."], ["A.", "B.", "C."]),
    (["A.", "B.", "C.", "D."], ["A.", "B.", "C."]),
])
def test_a_solved_first_problem_keeps_at_most_three_summary_lines(env, monkeypatch, summary, kept):
    db, jobs, runner = env
    real = test_session.turn_reply

    def reply(call):
        out = real(call)
        return {**out, "summary": summary} if "Your task: **try**" in call.prompt else out
    monkeypatch.setattr(test_session, "turn_reply", reply)
    test_session._teaching(db, jobs, runner, {"vec": "known", "proj": "partial", "len": "partial", "cos": None})
    q = test_session.answer_open(db, jobs, choice=0)
    done = next(i for i in test_session.view(db)["items"] if i["id"] == q["id"])
    assert done["correct"] and done["summary"] == kept


def test_an_older_four_line_summary_still_shows(env):
    db, jobs, runner = env
    sid = test_session._teaching(db, jobs, runner, {"vec": "known", "proj": "partial", "len": "partial", "cos": None})
    v = test_session.view(db)
    row = db.one("SELECT id, item FROM session_items WHERE session_id=? AND idea_key=? AND phase='try'",
                 (sid, v["plan"][v["current"]]))
    old = ["First.", "Second.", "Third.", "Fourth."]
    db.x("UPDATE session_items SET item=? WHERE id=?", (json.dumps({**json.loads(row["item"]), "summary": old}), row["id"]))
    q = test_session.answer_open(db, jobs, choice=0)
    done = next(i for i in test_session.view(db)["items"] if i["id"] == q["id"])
    assert done["summary"] == old
