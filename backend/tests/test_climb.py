"""The level climb (dsc.climb): placement starts low and goes up (rules R1-R10)."""

import copy
import math

import pytest

from dsc import climb

# Fixture prompts test understanding (meaning, predict, why, compare); none plugs numbers into a given formula.
PROMPTS = ("What does {i} mean in your own words?",
           "Predict what changes in the result when {i} is left out.",
           "Why must {i} hold before the next idea on the ladder works?",
           "Compare {i} with the idea one level below it: what does it add?")

TRUSTED = {"correct": True, "confidence": 0.9}
GUESSED = {"correct": True, "confidence": 0.5}
UNSET = {"correct": True, "confidence": None}
MISS = {"correct": False, "confidence": 0.9}
IDK = {"correct": None, "confidence": None}
FINAL = ("status", "reason", "result")
GUIDE = ("guide", "depth")


def q(qid, level, idea=None, branch="b", n=4):
    idea = idea or qid
    return {"id": qid, "branch_id": branch, "idea_id": idea, "level": level, "option_count": n,
            "text": PROMPTS[len(qid) % len(PROMPTS)].format(i=idea)}


def guide(kind, qid, correct=None):
    return {"kind": kind, "id": qid} if correct is None else {"kind": kind, "id": qid, "correct": correct}


def without(d, keys):
    return {k: v for k, v in d.items() if k not in keys}


def check(prev, event, new, bank):
    """Invariants after every accepted event."""
    qs = {x["id"]: x for x in bank}
    cap = new["cap"]
    assert new["count"] == len(new["used"]) == len(set(new["used"])) <= 12
    assert new["pending"] is None or new["pending"] == new["used"][-1]
    for b in new["branches"].values():
        assert 1 <= b["level"] <= cap and 1 <= b["request"] <= cap
        assert b["result"] is None or 1 <= b["result"] <= cap
        assert set(b["evidence"].values()) <= {"known", "uncertain", "gap"}
    for r in climb.outcome(new, bank).values():
        groups = [set(r["known"]), set(r["uncertain"]), set(r["gaps"]), set(r["untested"])]
        assert sum(map(len, groups)) == len(set().union(*groups))
    kind = event["kind"]
    if kind == "next":
        bid = event["branch"]
        if new["pending"] is not None:  # a fresh question of this branch at the requested level
            qid = new["pending"]
            assert qid not in prev["used"] and new["count"] == prev["count"] + 1
            want = prev["branches"][bid]["request"]  # equal up to float rounding only
            assert qs[qid]["branch_id"] == bid and abs(qs[qid]["level"] - want) <= 4 * max(
                math.ulp(qs[qid]["level"]), math.ulp(want))
        else:  # or the branch ended
            assert prev["branches"][bid]["status"] == "active" and new["branches"][bid]["status"] == "done"
            assert new["count"] == prev["count"]
        assert all(new["branches"][o] == prev["branches"][o] for o in new["branches"] if o != bid)
    elif kind == "answer":
        asked = qs[event["id"]]
        bid = asked["branch_id"]
        assert new["pending"] is None and new["count"] == prev["count"]
        if event["correct"] is not True:  # R5d
            assert new["branches"][bid]["request"] >= max(1, asked["level"] - 1)
        for o in new["branches"]:
            if o != bid:  # only the shared limit may end another branch
                assert without(new["branches"][o], FINAL) == without(prev["branches"][o], FINAL)
                if new["count"] < 12:
                    assert new["branches"][o] == prev["branches"][o]
    else:  # R7: guidance never moves placement
        assert without(new, ("branches",)) == without(prev, ("branches",))
        for o in new["branches"]:
            assert without(new["branches"][o], GUIDE) == without(prev["branches"][o], GUIDE)


def step(state, event, bank):
    before = copy.deepcopy((state, event, bank))
    new = climb.transition(state, event, bank)
    assert (state, event, bank) == before  # inputs never mutated
    check(state, event, new, bank)
    return new


def rejects(state, event, bank):
    before = copy.deepcopy((state, event, bank))
    with pytest.raises(ValueError):
        climb.transition(state, event, bank)
    assert (state, event, bank) == before


def ask(s, bank, branch="b"):
    return step(s, {"kind": "next", "branch": branch}, bank)


def reply(s, bank, how):
    return step(s, {"kind": "answer", "id": s["pending"], **how}, bank)


def play(s, bank, how, branch="b"):
    """Ask the branch's next question and answer it; returns the state and the id asked."""
    s = ask(s, bank, branch)
    qid = s["pending"]
    assert qid is not None, "the branch ended instead of asking"
    return reply(s, bank, how), qid


# --- start ---

def test_start_takes_the_given_starts_and_caps_at_topic_plus_one():
    s = climb.start(4, {"a": 1, "b": 3.5})
    assert (s["cap"], s["count"], s["used"], s["pending"]) == (5, 0, [], None)
    b = s["branches"]["b"]
    assert (b["level"], b["request"], b["lo"], b["hi"]) == (3.5, 3.5, None, None)
    assert (b["status"], b["reason"], b["result"], b["evidence"]) == ("active", None, None, {})
    assert s["branches"]["a"]["request"] == 1
    assert climb.start(2.5, {"b": 3.5})["cap"] == 3.5


@pytest.mark.parametrize("topic,branches", [
    (0.5, {"b": 1}), (True, {"b": 1}), (math.nan, {"b": 1}), (math.inf, {"b": 1}), ("3", {"b": 1}),
    (3, {}), (3, [("b", 1)]), (3, {"b": 4.5}), (3, {"b": 0.5}), (3, {"b": True}), (3, {"": 1}), (3, {1: 1}),
])
def test_start_rejects_invalid_input(topic, branches):
    with pytest.raises(ValueError):
        climb.start(topic, branches)


# --- R3/R4: trust ---

HOLDS = [(None, False), (0, False), (0.3, False), (0.3 + 1e-10, False), (0.31, False), (0.49, False), (0.5, False),
         (0.5 + 1e-6, True), (0.51, True), (0.7, True), (0.9, True), (1, True)]
# Just above 0.5 only two options still hold, through progress.guessed's tolerance on the chance line.
CHANCE = {2: [(0.5, False), (0.5 + 1e-10, False), (0.500001, True)],
          3: [(1 / 3, False), (0.333334, False), (0.5 + 1e-10, True)],
          4: [(0.25, False), (0.250001, False), (0.5 + 1e-10, True)],
          5: [(0.2, False), (0.200001, False), (0.5 + 1e-10, True)]}


@pytest.mark.parametrize("n", [2, 3, 4, 5])
def test_a_right_answer_advances_only_when_trusted(n):
    bank = [q("x", 2, n=n), q("y", 2, n=n), q("z", 3, n=n)]
    for conf, advances in HOLDS + CHANCE[n]:
        s, _ = play(climb.start(4, {"b": 2}), bank, {"correct": True, "confidence": conf})
        b = s["branches"]["b"]
        expected = (3, 2, {"x": "known"}) if advances else (2, None, {"x": "uncertain"})
        assert (b["request"], b["lo"], b["evidence"]) == expected, conf


@pytest.mark.parametrize("n", [3, 4, 5])
def test_confidence_just_above_half_advances_with_three_to_five_options(n):
    s, _ = play(climb.start(4, {"b": 2}), [q("x", 2, n=n)], {"correct": True, "confidence": 0.5000000001})
    b = s["branches"]["b"]
    assert (b["evidence"], b["lo"], b["request"]) == ({"x": "known"}, 2, 3)


@pytest.mark.parametrize("n", [2, 3, 4, 5])
@pytest.mark.parametrize("correct", [False, None])
def test_a_miss_goes_down_whatever_the_confidence(n, correct):
    for conf in (None, 0, 0.5, 0.9, 1):
        s, _ = play(climb.start(4, {"b": 2}), [q("x", 2, n=n)], {"correct": correct, "confidence": conf})
        b = s["branches"]["b"]
        assert (b["request"], b["hi"], b["lo"], b["evidence"]) == (1, 2, None, {"x": "gap"}), conf


@pytest.mark.parametrize("level,expected", [(1, 2), (2, 3), (2.5, 3.5), (1.25, 2.25), (4, 5), (4.5, 5)])
def test_trusted_right_goes_up_exactly_one_level_never_past_the_cap(level, expected):
    s, _ = play(climb.start(4, {"b": level}), [q("x", level)], TRUSTED)
    b = s["branches"]["b"]
    assert (b["level"], b["request"], b["lo"], b["status"]) == (level, expected, level, "active")


def test_trusted_right_at_the_cap_completes_the_branch():
    bank = [q("x", 4.5), q("y", 5)]
    s, _ = play(climb.start(4, {"b": 4.5}), bank, TRUSTED)
    assert s["branches"]["b"]["status"] == "active"  # requesting the cap alone does not complete
    s, qid = play(s, bank, TRUSTED)
    b = s["branches"]["b"]
    assert (qid, b["status"], b["reason"], b["result"]) == ("y", "done", "cap_reached", 5)


def test_a_guess_at_the_cap_holds_without_completing():
    bank = [q("x", 5), q("y", 5)]
    s, _ = play(climb.start(4, {"b": 5}), bank, GUESSED)
    b = s["branches"]["b"]
    assert (b["status"], b["request"], b["lo"]) == ("active", 5, None)
    s, qid = play(s, bank, TRUSTED)
    assert (qid, s["branches"]["b"]["reason"]) == ("y", "cap_reached")


GUESS_BANK = [q("g1", 2), q("g2", 2), q("g3", 2), q("h", 3), q("l", 1)]


def test_two_and_three_guesses_hold_the_level_until_it_runs_out():
    s = climb.start(4, {"b": 2})
    for how, expected in ((GUESSED, "g1"), (UNSET, "g2"), (GUESSED, "g3")):
        s, qid = play(s, GUESS_BANK, how)
        b = s["branches"]["b"]
        assert (qid, b["status"], b["request"], b["lo"], b["hi"], b["evidence"][qid]) == \
            (expected, "active", 2, None, None, "uncertain")
    s = ask(s, GUESS_BANK)
    b = s["branches"]["b"]
    assert (s["pending"], b["status"], b["reason"], b["result"]) == (None, "done", "exhausted", None)


@pytest.mark.parametrize("second,requested,lo,hi", [(TRUSTED, 3, 2, None), (MISS, 1, None, 2)])
def test_a_guess_then_a_decisive_answer(second, requested, lo, hi):
    s, _ = play(climb.start(4, {"b": 2}), GUESS_BANK, GUESSED)
    s, qid = play(s, GUESS_BANK, second)
    b = s["branches"]["b"]
    assert (qid, b["request"], b["lo"], b["hi"], b["status"]) == ("g2", requested, lo, hi, "active")


# --- R5: halving and descent ---

HALVING = [q("c5", 5), q("c6", 6), q("c55", 5.5), q("c525", 5.25)]


def test_a_miss_above_a_trusted_level_asks_the_midpoint():
    s, _ = play(climb.start(6, {"b": 5}), HALVING, TRUSTED)
    s, qid = play(s, HALVING, MISS)
    b = s["branches"]["b"]
    assert (qid, b["lo"], b["hi"], b["request"]) == ("c6", 5, 6, 5.5)
    s, qid = play(s, HALVING, MISS)
    b = s["branches"]["b"]
    assert (qid, b["lo"], b["hi"], b["request"], b["status"]) == ("c55", 5, 5.5, 5.25, "active")
    s, qid = play(s, HALVING, MISS)  # HI - LO is 0.25: the search ends at LO
    b = s["branches"]["b"]
    assert (qid, b["status"], b["reason"], b["result"]) == ("c525", "done", "bracket_closed", 5)


def test_a_trusted_right_at_the_midpoint_raises_lo_and_closes_the_bracket():
    s, _ = play(climb.start(6, {"b": 5}), HALVING, TRUSTED)
    s, _ = play(s, HALVING, MISS)
    s, qid = play(s, HALVING, TRUSTED)
    b = s["branches"]["b"]
    assert (qid, b["lo"], b["hi"], b["request"]) == ("c55", 5.5, 6, 6.5)
    assert (b["reason"], b["result"]) == ("bracket_closed", 5.5)


def test_a_gap_just_above_a_quarter_keeps_searching():
    bank = [q("p1", 5), q("p2", 5.5625), q("p3", 5.28125), q("p4", 5.140625)]
    s, _ = play(climb.start(4.5625, {"b": 5}), bank, TRUSTED)
    assert s["branches"]["b"]["request"] == 5.5625
    s, _ = play(s, bank, MISS)
    s, qid = play(s, bank, MISS)
    b = s["branches"]["b"]
    assert (qid, b["hi"] - b["lo"], b["status"], b["request"]) == ("p3", 0.28125, "active", 5.140625)
    s, qid = play(s, bank, MISS)
    b = s["branches"]["b"]
    assert (qid, b["reason"], b["result"]) == ("p4", "bracket_closed", 5)


def test_decimal_midpoint_selects_available_question():
    bank = [q("d12", 1.2), q("d22", 2.2), q("a17", 1.700000001), q("d17", 1.7)]  # a17 is nearby, not equal
    s, _ = play(climb.start(2, {"b": 1.2}), bank, TRUSTED)
    s, _ = play(s, bank, MISS)
    s = ask(s, bank)
    assert (s["pending"], s["branches"]["b"]["status"]) == ("d17", "active")


@pytest.mark.parametrize("start,how,expected", [
    (1.1, TRUSTED, "e21"), (1.7, TRUSTED, "e27"), (2.3, MISS, "e13"), (2.1, MISS, "e11")])
def test_decimal_steps_up_and_down_select_the_literal_level(start, how, expected):
    bank = [q(f"e{round(lv * 10)}", lv) for lv in (1.1, 1.3, 1.7, 2.1, 2.3, 2.7)]
    s, _ = play(climb.start(3, {"b": start}), bank, how)
    assert ask(s, bank)["pending"] == expected


def test_no_question_at_the_midpoint_ends_the_branch_at_lo_as_partial():
    bank = HALVING[:3]
    s, _ = play(climb.start(6, {"b": 5}), bank, TRUSTED)
    s, _ = play(s, bank, MISS)
    s, _ = play(s, bank, MISS)
    s = ask(s, bank)
    b = s["branches"]["b"]
    assert (s["pending"], b["status"], b["reason"], b["result"]) == (None, "done", "exhausted", 5)


@pytest.mark.parametrize("how", [MISS, IDK])
def test_misses_go_down_whole_levels_to_noob(how):
    bank = [q("l3", 3), q("l2", 2), q("l1a", 1, "count"), q("l1b", 1, "compare")]
    s = climb.start(4, {"b": 3})
    asked = []
    for _ in range(4):
        s, qid = play(s, bank, how)
        asked.append(qid)
    b = s["branches"]["b"]
    assert asked == ["l3", "l2", "l1a", "l1b"]
    assert (b["status"], b["reason"], b["result"], s["count"]) == ("done", "noob", 1, 4)
    rejects(s, {"kind": "next", "branch": "b"}, bank)


def test_fractional_misses_also_drop_one_whole_level():
    bank = [q("f35", 3.5), q("f25", 2.5), q("f15", 1.5), q("f1a", 1), q("f1b", 1)]
    s = climb.start(4, {"b": 3.5})
    asked = []
    for _ in range(5):
        s, qid = play(s, bank, MISS)
        asked.append(qid)
    assert asked == ["f35", "f25", "f15", "f1a", "f1b"]
    assert s["branches"]["b"]["reason"] == "noob"


# --- R6: level 1 ---

def test_a_second_level_one_miss_on_another_idea_is_noob():
    bank = [q("p", 1, "A"), q("r", 1, "A"), q("s", 1, "B")]
    s, _ = play(climb.start(3, {"b": 1}), bank, MISS)
    s, qid = play(s, bank, MISS)
    b = s["branches"]["b"]
    assert (qid, b["reason"], b["result"]) == ("s", "noob", 1)


@pytest.mark.parametrize("bank", [[q("p", 1, "A"), q("r", 1, "A")], [q("p", 1, "A")]])
def test_without_another_level_one_idea_the_branch_ends_partial(bank):
    s, _ = play(climb.start(3, {"b": 1}), bank, MISS)
    s = ask(s, bank)
    b = s["branches"]["b"]
    assert (s["pending"], b["status"], b["reason"], b["result"]) == (None, "done", "exhausted", None)


# --- R7: guidance ---

GUIDED = [q("m", 2), q("a", 1)]


def missed():
    s, _ = play(climb.start(4, {"b": 2}), GUIDED, MISS)
    return s


@pytest.mark.parametrize("events,depth", [
    ([], "small"),
    ([("hint", None)], "small"),
    ([("hint", None), ("retry", True)], "small"),
    ([("guidance", True), ("retry", True)], "small"),
    ([("guidance", False), ("retry", True)], "medium"),
    ([("guidance", False), ("guidance", True), ("retry", True)], "medium"),
    ([("hint", None), ("guidance", True), ("retry", False)], "deep"),
    ([("retry", False)], "deep"),
])
def test_guidance_sets_only_the_gap_depth(events, depth):
    s0 = s = missed()
    for kind, correct in events:
        s = step(s, guide(kind, "m", correct), GUIDED)
    assert without(s["branches"]["b"], GUIDE) == without(s0["branches"]["b"], GUIDE) and s["count"] == 1
    r = climb.outcome(s, GUIDED)["b"]
    assert (r["gaps"], r["known"]) == ({"m": depth}, [])


def test_guidance_rejects_unrelated_duplicate_and_malformed_events():
    s = missed()
    rejects(s, guide("hint", "a"), GUIDED)
    rejects(s, guide("guidance", "m"), GUIDED)
    rejects(s, {"kind": "retry", "id": "m", "correct": "yes"}, GUIDED)
    retried = step(s, guide("retry", "m", True), GUIDED)
    rejects(retried, guide("retry", "m", False), GUIDED)
    rejects(retried, guide("hint", "m"), GUIDED)
    asked = ask(s, GUIDED)  # the next placement question closes the old guidance
    assert asked["pending"] == "a"
    rejects(asked, guide("hint", "m"), GUIDED)
    rejects(asked, guide("hint", "a"), GUIDED)


def test_guidance_for_the_final_miss_after_the_branch_ended():
    bank = [q("p", 1, "A"), q("s", 1, "B")]
    s, _ = play(climb.start(3, {"b": 1}), bank, MISS)
    s, _ = play(s, bank, MISS)
    s = step(s, guide("retry", "s", False), bank)
    assert climb.outcome(s, bank)["b"]["gaps"] == {"A": "small", "B": "deep"}
    assert s["branches"]["b"]["reason"] == "noob"


# --- R9: branches ---

TWO = [q("a1", 1, "x", "a"), q("a2", 1, "y", "a"), q("b2", 2, branch="b"), q("b3", 3, branch="b")]


def test_branches_are_independent():
    s, _ = play(climb.start(4, {"a": 1, "b": 2}), TWO, MISS, "a")
    s = ask(s, TWO, "b")
    s = step(s, guide("guidance", "a1", False), TWO)  # guidance for a while b waits
    assert s["pending"] == "b2"
    s = reply(s, TWO, TRUSTED)
    b_before = s["branches"]["b"]
    s, qid = play(s, TWO, MISS, "a")
    assert (qid, s["branches"]["a"]["reason"]) == ("a2", "noob")
    assert s["branches"]["b"] == b_before
    s, _ = play(s, TWO, TRUSTED, "b")
    s = ask(s, TWO, "b")
    a, b = s["branches"]["a"], s["branches"]["b"]
    assert (a["reason"], a["result"], b["reason"], b["result"]) == ("noob", 1, "exhausted", 3)
    rejects(s, {"kind": "next", "branch": "a"}, TWO)


def test_only_one_unanswered_question_at_a_time():
    s = ask(climb.start(4, {"a": 1, "b": 2}), TWO, "a")
    rejects(s, {"kind": "next", "branch": "b"}, TWO)
    rejects(s, {"kind": "next", "branch": "a"}, TWO)


# --- R8: limit ---

LADDER = [q(f"q{i:02d}", i) for i in range(1, 14)]


def climb_to_twelve(topic, bank):
    s = climb.start(topic, {"b": 1})
    for i in range(1, 12):
        s, qid = play(s, bank, TRUSTED)
        assert qid == f"q{i:02d}"
    b = s["branches"]["b"]
    assert (s["count"], s["pending"], b["status"], b["request"]) == (11, None, "active", 12)
    s = ask(s, bank)
    assert (s["count"], s["pending"], s["branches"]["b"]["status"]) == (12, "q12", "active")
    return s


@pytest.mark.parametrize("how,result,evidence", [(TRUSTED, 12, "known"), (MISS, 11, "gap")])
def test_question_twelve_is_answered_and_thirteen_never_issued(how, result, evidence):
    s = reply(climb_to_twelve(20, LADDER), LADDER, how)
    b = s["branches"]["b"]
    assert (b["status"], b["reason"], b["result"], b["evidence"]["q12"]) == ("done", "question_limit", result, evidence)
    rejects(s, {"kind": "next", "branch": "b"}, LADDER)


def test_question_twelve_at_the_cap_completes_instead_of_hitting_the_limit():
    s = reply(climb_to_twelve(11, LADDER[:12]), LADDER[:12], TRUSTED)
    b = s["branches"]["b"]
    assert (b["reason"], b["result"]) == ("cap_reached", 12)


def test_the_limit_ends_active_branches_and_keeps_finished_outcomes():
    bank = [q("a21", 21, branch="a"), q("c01", 1, branch="c")] + [q(f"b{i:02d}", i) for i in range(1, 13)]
    s, _ = play(climb.start(20, {"a": 21, "b": 1, "c": 1}), bank, TRUSTED, "a")
    for _ in range(11):
        s, _ = play(s, bank, TRUSTED)
    a, b, c = (s["branches"][x] for x in "abc")
    assert s["count"] == 12
    assert (a["reason"], a["result"]) == ("cap_reached", 21)
    assert (b["reason"], b["result"]) == ("question_limit", 11)
    assert (c["status"], c["reason"], c["result"]) == ("done", "question_limit", None)
    assert climb.outcome(s, bank)["c"]["untested"] == ["c01"]


# --- R10: validation, determinism, isolation ---

BASE = [q("x", 2), q("y", 2)]


def broken(**change):
    return [{**q("x", 2), **change}]


@pytest.mark.parametrize("bank", [
    "x", ["x"], [q("x", 2), q("x", 2)], [without(q("x", 2), ("id",))],
    broken(id=""), broken(id=7), broken(branch_id="zz"), broken(branch_id=""), broken(idea_id=None),
    broken(level=0.5), broken(level=4.5), broken(level=True), broken(level=math.nan), broken(level="2"),
    broken(option_count=1), broken(option_count=6), broken(option_count=True), broken(option_count=4.0),
])
def test_malformed_banks_are_rejected_without_change(bank):
    rejects(climb.start(3, {"b": 2}), {"kind": "next", "branch": "b"}, bank)


@pytest.mark.parametrize("event", [
    "next", None, {"kind": "jump", "branch": "b"}, {"branch": "b"}, {"kind": "next"},
    {"kind": "next", "branch": "zz"}, {"kind": "next", "branch": ["b"]},
    {"kind": "answer", "id": "x", **TRUSTED}, guide("hint", "x"),
])
def test_invalid_events_are_rejected_without_change(event):
    rejects(climb.start(3, {"b": 2}), event, BASE)


@pytest.mark.parametrize("event", [
    {"kind": "next", "branch": "b"},
    {"kind": "answer", "id": "y", **TRUSTED},
    {"kind": "answer", "id": "x", "confidence": 0.9},
    {"kind": "answer", "id": "x", "correct": "yes", "confidence": 0.9},
    {"kind": "answer", "id": "x", "correct": 1, "confidence": 0.9},
    *({"kind": "answer", "id": "x", "correct": True, "confidence": c}
      for c in (1.5, -0.1, math.nan, math.inf, True, "0.9")),
])
def test_invalid_answers_are_rejected_without_change(event):
    rejects(ask(climb.start(3, {"b": 2}), BASE), event, BASE)


def test_a_second_answer_to_the_same_question_is_rejected():
    s = reply(ask(climb.start(3, {"b": 2}), BASE), BASE, TRUSTED)
    rejects(s, {"kind": "answer", "id": "x", **TRUSTED}, BASE)


@pytest.mark.parametrize("change", [{"level": 3}, {"idea_id": "other"}, {"option_count": 2}, {"branch_id": "a"}])
def test_an_asked_id_cannot_change_its_meaning(change):
    s = ask(climb.start(3, {"a": 1, "b": 2}), BASE)
    rejects(s, {"kind": "answer", "id": "x", **TRUSTED}, [{**q("x", 2), **change}, q("y", 2)])


def test_selection_is_deterministic_and_never_substitutes_a_nearby_level():
    bank = [q("y", 2), q("w", 3), q("x", 2), q("v", 1)]
    s0 = climb.start(3, {"b": 2})
    assert ask(s0, bank)["pending"] == "x"
    assert ask(s0, bank[::-1])["pending"] == "x"
    for other in ([q("v", 1), q("w", 3)], []):
        s = ask(s0, other)
        b = s["branches"]["b"]
        assert (s["pending"], s["count"], b["status"], b["reason"], b["result"]) == \
            (None, 0, "done", "exhausted", None)


def test_returned_state_shares_nothing_with_its_inputs():
    bank = [q("x", 2), q("y", 2)]
    s0 = climb.start(3, {"b": 2})
    s1 = ask(s0, bank)
    s2 = reply(s1, bank, GUESSED)
    s2["branches"]["b"]["evidence"]["x"] = "known"
    s2["seen"]["x"]["level"] = 3
    bank[0]["level"] = 3
    assert s1["branches"]["b"]["evidence"] == {} and s1["seen"]["x"]["level"] == 2
    assert s0["seen"] == {}


def test_outcome_keeps_known_uncertain_gap_and_untested_apart():
    bank = [q("g", 2), q("k", 2), q("m", 3), q("u", 1)]
    s = climb.start(3, {"b": 2})
    for how in (GUESSED, TRUSTED, MISS):
        s, _ = play(s, bank, how)
    s = ask(s, bank)  # nothing at 2.5
    assert climb.outcome(s, bank) == {"b": {
        "status": "done", "reason": "exhausted", "level": 2, "known": ["k"], "uncertain": ["g"],
        "gaps": {"m": "small"}, "untested": ["u"]}}


def test_the_latest_placement_evidence_for_an_idea_wins():
    bank = [q("s1", 2, "same"), q("s2", 2, "same")]
    s, _ = play(climb.start(3, {"b": 2}), bank, GUESSED)
    s, _ = play(s, bank, TRUSTED)
    r = climb.outcome(s, bank)["b"]
    assert (r["known"], r["uncertain"], r["untested"]) == (["same"], [], [])


# --- exhaustive short histories ---

CHOICES = (TRUSTED, GUESSED, UNSET, MISS)
GUIDES = ((), (("hint", None), ("guidance", False), ("retry", True)), (("guidance", True), ("retry", False)))


def ladder(branch, per_level):
    levels = [1 + i / 4 for i in range(9)] if per_level == 2 else [1, 2, 3]
    return [q(f"{branch}{lv}-{k}", lv, branch=branch) for lv in levels for k in range(per_level)]


FIXTURES = [({"a": 2}, ("a",), ladder("a", 2)), ({"a": 2}, ("a",), ladder("a", 1))] + [
    ({"a": 2, "b": 1.5}, order, ladder("a", per) + ladder("b", per))
    for order in (("a", "b"), ("b", "a")) for per in (2, 1)]


def issue(s, bank, order):
    """Ask the next branch in turn until a question is pending or every branch has ended."""
    while s["pending"] is None:
        active = [o for o in order if s["branches"][o]["status"] == "active"]
        if not active:
            break
        s = step(s, {"kind": "next", "branch": active[s["count"] % len(active)]}, bank)
    return s


def finished(s):
    for b in s["branches"].values():
        assert b["status"] == "done"
        if b["reason"] == "noob":
            assert len(set(b["floor_misses"])) >= 2 and b["result"] == 1
        elif b["reason"] == "cap_reached":
            assert b["result"] == b["lo"] == s["cap"]
        else:
            assert b["reason"] in ("bracket_closed", "exhausted", "question_limit") and b["result"] == b["lo"]


def explore(s, bank, order, path=()):
    """Every answer sequence up to 4 long, each continued to its end with every answer kind as the policy."""
    s = issue(s, bank, order)
    if s["pending"] is None:
        finished(s)
        return 1
    ends = 0
    for how in CHOICES if len(path) <= 4 else path[-1:]:
        qid = s["pending"]
        t = step(s, {"kind": "answer", "id": qid, **how}, bank)
        if how is MISS:
            for kind, correct in GUIDES[len(path) % 3]:
                t = step(t, guide(kind, qid, correct), bank)
        ends += explore(t, bank, order, path + (how,))
    return ends


@pytest.mark.parametrize("starts,order,bank", FIXTURES)
def test_every_short_history_keeps_the_invariants(starts, order, bank):
    assert explore(climb.start(2, starts), bank, order) >= 4
