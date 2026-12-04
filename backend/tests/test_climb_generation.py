"""Generation for the level climb (dsc.climb_gen, SPEC §55): ladder, question bank, guidance, and their checks."""

import pytest

from dsc import climb, climb_gen, mcq
from dsc.climb_gen import IDK
from dsc.db import loads


def job(env, kind, **data):
    db, jobs, _ = env
    jid = jobs.enqueue(kind, kind, data)
    row = db.one("SELECT status, output, error FROM jobs WHERE id=?", (jid,))
    return row["status"], loads(row["output"], None), row["error"]


def rung(key, level, prereqs=(), same_as="", title=None):
    return {"key": key, "title": title or key.title(), "statement": f"{key} in one line", "level": level,
            "branch": "Main", "prereq_keys": list(prereqs), "same_as": same_as}


LADDER_OUT = {"topic_level": 2, "rungs": [
    rung("adding", 1, same_as="no-such-node", title="Adding amounts"),
    rung("vec", 2, ["adding"], same_as="c-vectors", title="Vectors"),
    rung("lin", 3, ["vec"], same_as="c-lincomb", title="Linear combinations")]}


def make_ladder(env, out=LADDER_OUT):
    env[2].responses["Climb"] = out
    status, ladder, error = job(env, "climb_ladder", topic="Linear combinations of vectors", profile="codes daily")
    assert status == "done", error
    return ladder


# ---------------------------------------------------------------- the ladder and its reviewer

def lad(*rungs, cap=3):
    return {"topic": "t", "topic_level": cap - 1, "cap": cap, "rungs": [
        {"id": i, "title": f"title {i}", "statement": "s", "level": lv, "branch": b, "prereqs": list(p)}
        for i, lv, b, p in rungs]}


VALID = (("a", 1, "x", ()), ("b", 2, "x", ("a",)), ("c", 3, "x", ("b",)), ("d", 1, "y", ()), ("e", 2, "y", ("d", "a")))


def test_the_reviewer_passes_a_valid_ladder():
    assert climb_gen.review(lad(*VALID)) == []


@pytest.mark.parametrize("rungs,problem", [
    ((("a", 1, "x", ()), ("b", 2, "x", ("c",)), ("c", 2.5, "x", ("b",))), "cycle"),
    ((("a", 1, "x", ()), ("b", 2, "x", ("zz",))), "missing prerequisite zz"),
    ((("a", 1, "x", ()), ("b", 1, "x", ("a",))), "does not rise"),
    ((("a", 1, "x", ()), ("d", 2, "y", ("a",))), "branch y has no level-1 idea"),
    ((("a", 1, "x", ()), ("b", 4, "x", ("a",))), "not between 1 and the cap 3"),
    ((("a", 1, "x", ()), ("a", 2, "x", ())), "duplicate idea: a"),
])
def test_the_reviewer_rejects_a_broken_ladder(rungs, problem):
    assert any(problem in p for p in climb_gen.review(lad(*rungs)))


def test_a_ladder_with_the_same_idea_under_two_ids_is_rejected():
    ladder = lad(("a", 1, "x", ()), ("b", 2, "x", ("a",)))
    ladder["rungs"][1]["title"] = "Title  A"  # same idea as "title a"
    assert climb_gen.review(ladder) == ["duplicate idea: b"]


def test_the_ladder_reuses_graph_node_ids_and_gives_new_ideas_new_ids(env):
    ladder = make_ladder(env)
    assert "c-vectors: Vectors" in env[2].calls[-1][1].prompt  # the existing ideas were offered
    assert (ladder["topic_level"], ladder["cap"]) == (2, 3)
    assert [(r["id"], r["level"], r["branch"], r["prereqs"]) for r in ladder["rungs"]] == [
        ("idea-adding-amounts", 1, "main", []), ("c-vectors", 2, "main", ["idea-adding-amounts"]),
        ("c-lincomb", 3, "main", ["c-vectors"])]


def test_a_broken_ladder_is_asked_again_once_then_the_job_fails(env):
    above = {"topic_level": 2, "rungs": [rung("a", 1), rung("b", 4, ["a"])]}
    replies = [above, LADDER_OUT]
    env[2].responses["Climb"] = lambda call: replies.pop(0)
    status, ladder, _ = job(env, "climb_ladder", topic="Linear combinations", profile="")
    assert status == "done" and ladder["cap"] == 3
    assert "not between 1 and the cap 3" in env[2].calls[-1][1].prompt  # the second ask names the problem

    env[2].responses["Climb"] = above
    status, _, error = job(env, "climb_ladder", topic="Linear combinations", profile="")
    assert status == "failed" and "failed the checks twice" in error and "not between 1 and the cap" in error


# ---------------------------------------------------------------- questions

GOOD = {
    "meaning": {"kind": "meaning", "prompt": "What does the weight of one part in a weighted sum tell you?",
                "options": ["How much that part counts in the total", "How many parts the sum has",
                            "The order in which the parts are added", "Which part is the largest"],
                "explanation": "A bigger weight makes that part count more.", "answer": 0},
    "predict": {"kind": "predict", "prompt": "You add 2 points to every score in a list. What happens to the average?",
                "options": ["It goes up by 2", "It stays the same", "It doubles", "It goes up by 2 times the count"],
                "explanation": "Every score moves up by 2, so their middle moves up by 2.", "answer": 0},
    "why": {"kind": "why", "prompt": "Why do you add two arrows one direction at a time?",
            "options": ["A step east does not change how far north you are", "Arrows must have the same length",
                        "East always comes before north", "Adding mixes the two directions together"],
            "explanation": "The two directions do not change each other, so each adds on its own.", "answer": 0},
    "compare": {"kind": "compare", "prompt": "Which takes you farther from the start: two 3 m steps the same way, or "
                                             "two 3 m steps in opposite ways?",
                "options": ["Two steps the same way", "Two steps in opposite ways", "Both take you equally far"],
                "explanation": "Opposite steps cancel; steps the same way add up.", "answer": 0},
}


@pytest.mark.parametrize("kind", sorted(GOOD))
def test_a_good_question_of_each_kind_passes_at_level_1(kind):
    assert climb_gen.check_question(GOOD[kind], 1) == []


def bad(**change):
    return {**GOOD["meaning"], **change}


PLUG_IN = {"kind": "predict", "prompt": "Use $y = 2x + 1$. What is $y$ when $x = 3$?",
           "options": ["7", "6", "$5$", "9 m"], "explanation": "2 times 3 plus 1 is 7.", "answer": 0}


@pytest.mark.parametrize("q,level", [
    (PLUG_IN, 3),
    ({k: v for k, v in GOOD["meaning"].items() if k != "kind"}, 1),
    (bad(kind="recall"), 1),
    (bad(prompt="What does $\\sum_i w_i x_i$ give you?"), 1),
    (bad(prompt="What does a weight w = 2 do?"), 1.5),
    (bad(options=["All of the above", "How many parts", "The order", "The largest part"]), 1),
    (bad(options=["How much it counts", "none of the above"]), 1),
    (bad(options=["How much it counts", "I don't know"]), 1),
    (bad(options=["How much it counts"]), 1),
    (bad(options=["a", "b", "c", "d", "e", "f"]), 1),
    (bad(answer=4), 1),
    (bad(answer=-1), 1),
    (bad(answer=True), 1),
    (bad(explanation=""), 1),
    (bad(prompt=" ".join(["word"] * 50)), 1),
])
def test_the_validator_rejects_a_question_that_breaks_a_rule(q, level):
    assert climb_gen.check_question(q, level) != []


def test_symbols_are_fine_from_level_2_and_a_calculation_with_worded_options_passes():
    assert climb_gen.check_question(bad(prompt="What does $\\sum_i w_i x_i$ give you?"), 2) == []
    assert climb_gen.check_question({**PLUG_IN, "options": ["It grows by 2 for each step of x", "It stays 1",
                                                            "It doubles", "It grows by 1"]}, 3) == []


def batch(*qs):
    return {"questions": [dict(q) for q in qs]}


def test_generation_jobs_return_a_playable_bank(env):
    ladder = make_ladder(env)
    env[2].responses["Climb"] = batch(GOOD["meaning"], GOOD["why"])
    bank = []
    for level in (1.2, 2.2, 1.7):
        status, out, error = job(env, "climb_questions", ladder=ladder, branch="main", level=level, n=1)
        assert status == "done", error
        bank += out["bank"]
    assert [(q["level"], q["idea_id"], q["option_count"]) for q in bank] == [
        (1.2, "c-vectors", 4), (2.2, "c-lincomb", 4), (1.7, "c-vectors", 4)]
    near = {**bank[2], "id": "a17", "level": 1.700000001}  # sorts first; a nearby level, not the request
    bank.append(near)
    s = climb.transition(climb.start(2, {"main": 1.2}), {"kind": "next", "branch": "main"}, bank)
    assert s["pending"] == bank[0]["id"]
    s = climb.transition(s, {"kind": "answer", "id": s["pending"], "correct": True, "confidence": 0.9}, bank)
    s = climb.transition(s, {"kind": "next", "branch": "main"}, bank)
    assert s["pending"] == bank[1]["id"]
    s = climb.transition(s, {"kind": "answer", "id": s["pending"], "correct": False, "confidence": 0.9}, bank)
    s = climb.transition(s, {"kind": "next", "branch": "main"}, bank)  # midpoint of 1.2 and 2.2
    assert (s["pending"], s["branches"]["main"]["status"]) == (bank[2]["id"], "active")


@pytest.mark.parametrize("level,branch", [(True, "main"), (0.5, "main"), (3.5, "main"), (float("nan"), "main"),
                                          (1, "nope")])
def test_a_question_job_for_an_invalid_level_or_branch_fails(env, level, branch):
    ladder = make_ladder(env)
    env[2].responses["Climb"] = batch(GOOD["meaning"])
    status, _, error = job(env, "climb_questions", ladder=ladder, branch=branch, level=level, n=1)
    assert status == "failed" and error


def test_a_bad_batch_is_asked_again_once_then_the_job_fails(env):
    ladder = make_ladder(env)
    replies = [batch(PLUG_IN), batch(GOOD["predict"])]
    env[2].responses["Climb"] = lambda call: replies.pop(0)
    status, out, _ = job(env, "climb_questions", ladder=ladder, branch="main", level=3, n=1)
    assert status == "done" and out["bank"][0]["kind"] == "predict"
    assert "(Q2)" in env[2].calls[-1][1].prompt

    calls = len(env[2].calls)
    env[2].responses["Climb"] = batch(GOOD["meaning"])  # one question where two are needed
    status, _, error = job(env, "climb_questions", ladder=ladder, branch="main", level=1, n=2)
    assert status == "failed" and "give 2 questions, not 1" in error and len(env[2].calls) == calls + 2


TWO_BASICS = {"topic_level": 1, "rungs": [
    rung("adding", 1, title="Adding amounts"), rung("steps", 1, title="Steps on a line"),
    rung("vec", 2, ["adding", "steps"], title="Vectors")]}


def test_excluding_a_missed_basic_idea_selects_the_other_one(env):
    ladder = make_ladder(env, TWO_BASICS)
    env[2].responses["Climb"] = batch(GOOD["meaning"])
    bank = []
    for exclude in ([], ["idea-adding-amounts"]):
        status, out, error = job(env, "climb_questions", ladder=ladder, branch="main", level=1, n=1, exclude=exclude)
        assert status == "done", error
        bank += out["bank"]
    assert [q["idea_id"] for q in bank] == ["idea-adding-amounts", "idea-steps-on-a-line"]
    s = climb.start(1, {"main": 1})
    for _ in range(2):  # a miss on each basic idea is the Noob result, not an exhausted branch
        s = climb.transition(s, {"kind": "next", "branch": "main"}, bank)
        s = climb.transition(s, {"kind": "answer", "id": s["pending"], "correct": False, "confidence": 0.9}, bank)
    assert (s["branches"]["main"]["reason"], s["branches"]["main"]["result"]) == ("noob", 1.0)


def test_a_question_job_with_every_idea_at_the_level_excluded_fails(env):
    ladder = make_ladder(env, TWO_BASICS)
    env[2].responses["Climb"] = batch(GOOD["meaning"])
    status, _, error = job(env, "climb_questions", ladder=ladder, branch="main", level=1, n=1,
                           exclude=["idea-adding-amounts", "idea-steps-on-a-line"])
    assert status == "failed" and "no idea at level 1" in error


def test_each_question_is_shuffled_once_and_its_answer_follows(env, monkeypatch):
    ladder = make_ladder(env)
    monkeypatch.setattr(mcq, "SHUFFLE", True)
    monkeypatch.setattr(mcq.random, "shuffle", lambda xs: xs.reverse())  # a second shuffle would undo the first
    env[2].responses["Climb"] = batch(GOOD["meaning"])
    _, out, _ = job(env, "climb_questions", ladder=ladder, branch="main", level=1, n=1)
    q = out["bank"][0]
    assert q["options"] == GOOD["meaning"]["options"][::-1] and q["answer"] == 3
    assert q["options"][q["answer"]] == "How much that part counts in the total"


# ---------------------------------------------------------------- guidance

@pytest.mark.parametrize("wrong,confidence,plan", [
    (1, None, (1, 2, False)), (1, 0, (0, 0, False)), (1, 0.3, (0, 0, False)), (1, 0.5, (1, 2, False)),
    (1, 0.7, (1, 2, False)), (1, 0.9, (1, 3, True)), (1, 1.0, (1, 3, True)), (IDK, None, (0, 0, False))])
def test_guidance_depth_follows_the_confidence_of_the_miss(wrong, confidence, plan):
    assert climb_gen.depth(wrong, confidence) == plan


QUESTION = {**GOOD["meaning"], "id": "q1"}
RIGHT = QUESTION["options"][0]


def step(kind="step", point="", prompt="Two parts have weights 1 and 3. Which one moves the total more?",
         options=("The one with weight 3", "The one with weight 1"), answer=0):
    return {"kind": kind, "point": point, "prompt": prompt, "options": list(options),
            "explanation": "A bigger weight scales its part more.", "answer": answer}


COUNTER = step("counter_case", prompt="If the weight said how many parts there are, what would weights 1 and 3 on "
                                      "the same two parts mean?")
LAST = step(prompt="So what does the weight of one part tell you?", options=(RIGHT, "How many parts the sum has"))


@pytest.mark.parametrize("out,plan,missing", [
    ({"hint": "", "steps": [step()]}, (0, 0, False), []),                          # a hint only: no steps
    ({"hint": f"It is: {RIGHT}.", "steps": []}, (0, 0, False), []),                # a hint that gives it away
    ({"hint": "", "steps": [step(), step(), step()]}, (1, 2, False), []),          # too many steps
    ({"hint": "", "steps": []}, (1, 2, False), []),                                # no steps
    ({"hint": "", "steps": [step(), LAST]}, (1, 3, True), []),                     # Sure: no counter-case first
    ({"hint": "", "steps": [COUNTER, LAST, step()]}, (1, 3, True), []),            # the answer before the last step
    ({"hint": "", "steps": [step(options=("only one",))]}, (1, 2, False), []),     # 2 to 3 options per step
    ({"hint": "", "steps": [step(answer=2)]}, (1, 2, False), []),                  # a bad answer index
    ({"hint": "", "steps": [step(point="something else")]}, (1, 2, False), ["weights scale parts"]),
])
def test_the_guidance_check_rejects(out, plan, missing):
    assert climb_gen.check_guidance(out, QUESTION, plan, missing) != []


def test_a_sure_miss_gets_steps_that_start_with_a_counter_case(env):
    env[2].responses["Climb"] = {"hint": "", "steps": [COUNTER, step(), LAST]}
    status, out, error = job(env, "climb_guidance", question=QUESTION, wrong_choice=1, confidence=0.9)
    assert status == "done", error
    assert [s["kind"] for s in out["steps"]] == ["counter_case", "step", "step"] and out["hint"] == ""
    assert "1 to 3 steps" in env[2].calls[-1][1].prompt and "How many parts the sum has" in env[2].calls[-1][1].prompt


def test_i_dont_know_gets_one_hint_only(env):
    env[2].responses["Climb"] = {"hint": "Think of a part that counts three times.", "steps": []}
    status, out, error = job(env, "climb_guidance", question=QUESTION, wrong_choice=IDK, confidence=None)
    assert status == "done", error
    assert out == {"hint": "Think of a part that counts three times.", "steps": []}
    assert "one hint only" in env[2].calls[-1][1].prompt


def test_missing_points_drive_the_steps_of_an_explain_back(env):
    missing = ["A weight scales its part", "Weights can be negative"]
    seen = []

    def reply(call):
        seen.append(call.prompt)
        return {"hint": "", "steps": [step(point=missing[1])]}
    env[2].responses["Climb"] = reply
    explain = {"id": "e1", "prompt": "Explain what a weighted sum does."}
    status, out, error = job(env, "climb_guidance", question=explain, wrong_choice=None, confidence=0.7,
                             missing_points=missing)
    assert status == "done", error
    assert out["steps"][0]["point"] == "Weights can be negative" and all(m in seen[0] for m in missing)


def test_guidance_that_gives_the_answer_away_early_fails_after_one_more_ask(env):
    env[2].responses["Climb"] = {"hint": "", "steps": [LAST, step()]}
    status, _, error = job(env, "climb_guidance", question=QUESTION, wrong_choice=2, confidence=0.5)
    assert status == "failed" and "step 1 gives away the answer before the last step" in error
    assert len(env[2].calls) == 2


def test_a_fractional_level_asks_the_idea_above_in_an_easier_form(env):
    ladder = make_ladder(env)
    env[2].responses["Climb"] = batch(GOOD["meaning"])
    for level, idea, form in ((2, "c-vectors", "full:"), (2.5, "c-lincomb", "easier:"), (1.25, "c-vectors", "easier:")):
        status, out, error = job(env, "climb_questions", ladder=ladder, branch="main", level=level, n=1)
        assert status == "done", error
        assert out["bank"][0]["idea_id"] == idea
        assert f"Form of the question: {form}" in env[2].calls[-1][1].prompt
