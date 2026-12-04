"""Generation for the level climb (SPEC §55): the ladder of ideas, the question bank and the guided sub-thread.

Each function is one call on the "Climb" route, and code checks every answer before it is used: the ladder with
``review`` (the graph reviewer), each question with ``check_question``, each guidance with ``check_guidance``. An
answer that fails is asked again once, with its problems; a second failure fails the job with those problems.
``climb.transition`` consumes the bank; nothing here moves levels.
"""

from __future__ import annotations

import graphlib
import math
import re
import secrets
from typing import TYPE_CHECKING, Callable

from . import climb, graph, mcq
from .providers import Call

if TYPE_CHECKING:
    from .jobs import Jobs

ROLE = "Climb"
KINDS = ("meaning", "predict", "why", "compare")  # Q1
IDK = "idk"            # the wrong choice of "I don't know"
PLAIN_BELOW = 2        # Q3: rungs below this level use plain words and numbers, no symbols
MAX_WORDS = 60         # Q5, lean: word count as a proxy for "under 30 seconds"; time real answers to tune it
REVEAL_MIN = 8         # lean: a right option shorter than this ("Yes", "4") is not searched for in the guidance

_ALL = re.compile(r"\b(all|none) of the above\b", re.I)
_IDK = re.compile(r"^\s*i (don't|do not) know\W*$", re.I)
_SYMBOL = re.compile(r"[$\\^_=√∑∏∫∂∞≤≥≠±×÷·∈→Ͱ-Ͽ]")  # LaTeX, formula signs, Greek letters
# lean: Q2 is caught when the prompt gives an equation and numbers and every option is a bare number (with a unit);
# a plug-in question with worded options passes, and the prompt rule must stop it.
_NUMBER = re.compile(r"^[\s$]*[-+−]?\d[\d.,]*\s*[A-Za-z%°/]{0,5}[\s$.]*$")

LADDER_SCHEMA = {"type": "object", "required": ["topic_level", "rungs"], "properties": {
    "topic_level": {"type": "number"},
    "rungs": {"type": "array", "minItems": 1, "items": {"type": "object", "required": [
        "key", "title", "statement", "level", "branch", "prereq_keys", "same_as"], "properties": {
        "key": {"type": "string"}, "title": {"type": "string"}, "statement": {"type": "string"},
        "level": {"type": "number"}, "branch": {"type": "string"},
        "prereq_keys": {"type": "array", "items": {"type": "string"}}, "same_as": {"type": "string"}}}}}}

QUESTIONS_SCHEMA = {"type": "object", "required": ["questions"], "properties": {"questions": {
    "type": "array", "minItems": 1, "items": {**mcq.SCHEMA, "required": ["kind", *mcq.SCHEMA["required"]],
                                              "properties": {"kind": {"enum": list(KINDS)}, **mcq.SCHEMA["properties"]}}}}}

GUIDANCE_SCHEMA = {"type": "object", "required": ["hint", "steps"], "properties": {
    "hint": {"type": "string"},
    "steps": {"type": "array", "items": {"type": "object", "required": [
        "kind", "point", "prompt", "options", "explanation", "answer"], "properties": {
        "kind": {"enum": ["counter_case", "step"]}, "point": {"type": "string"}, "prompt": {"type": "string"},
        "options": {"type": "array", "minItems": 2, "maxItems": 3, "items": {"type": "string"}},
        "explanation": {"type": "string"}, "answer": {"type": "integer"}}}}}}


def _ask(jobs: Jobs, jid: int, name: str, schema: dict, build: Callable, **fields: object):
    """One model call checked by ``build(answer) -> (value, problems)``; asked again once with the problems."""
    from .jobs import prompt
    text = prompt(name, **fields)
    for _ in range(2):
        out = jobs.call(jid, ROLE, Call(prompt=text, schema=schema, model="sonnet", timeout=180))
        value, problems = build(out if isinstance(out, dict) else {})
        if not problems:
            return value
        jobs.progress(jid, "rejected: " + "; ".join(problems)[:300])
        text = prompt(name, **fields) + "\n\nYour last answer was rejected. Fix these problems:\n" + \
            "\n".join(f"- {p}" for p in problems)
    raise ValueError(f"{name}: the answer failed the checks twice: " + "; ".join(problems))


# ---------------------------------------------------------------- the ladder

def review(ladder: dict) -> list[str]:
    """The graph reviewer: every problem of the ladder (empty when it is sound)."""
    cap, out, by_id, titles, lv = ladder["cap"], [], {}, set(), {}
    for r in ladder["rungs"]:
        rid, title = r.get("id"), " ".join(str(r.get("title") or "").lower().split())
        if not isinstance(rid, str) or not rid or not isinstance(r.get("branch"), str) or not r["branch"]:
            out.append(f"idea {title!r} has no id or no branch")
            continue
        if rid in by_id or title in titles:
            out.append(f"duplicate idea: {rid}")
        by_id[rid] = r
        titles.add(title)
        try:
            lv[rid] = climb._num(r.get("level"), 1, cap, "level")
        except ValueError:
            out.append(f"{rid}: level {r.get('level')!r} is not between 1 and the cap {cap:g}")
    if not by_id:
        return out + ["the ladder has no ideas"]
    for rid, r in by_id.items():
        for p in r.get("prereqs") or []:
            if p not in by_id:
                out.append(f"{rid}: missing prerequisite {p}")
            elif p in lv and rid in lv and not lv[p] < lv[rid]:
                out.append(f"{rid}: its level does not rise above its prerequisite {p}")
    try:
        tuple(graphlib.TopologicalSorter({i: [p for p in r.get("prereqs") or [] if p in by_id]
                                          for i, r in by_id.items()}).static_order())
    except graphlib.CycleError as e:
        out.append("prerequisite cycle: " + " -> ".join(e.args[1]))
    for b in sorted({r["branch"] for r in by_id.values()}):
        if not any(lv.get(i) == 1 for i, r in by_id.items() if r["branch"] == b):
            out.append(f"branch {b} has no level-1 idea")
    return out


def ladder(jobs: Jobs, jid: int, topic: str, profile_summary: str) -> dict:
    """The ideas from the most basic one (level 1) up to the topic (level T) and one level above it (cap = T + 1),
    in one or more branches. An idea already in the knowledge graph keeps its node id."""
    from .jobs import slug
    known = graph.candidates(jobs.db, topic, k=30)
    ids = {n["id"] for n in known}

    def build(out: dict) -> tuple[dict | None, list[str]]:
        try:
            cap = climb._num(out.get("topic_level"), 1, math.inf, "topic level") + 1
        except ValueError as e:
            return None, [str(e)]
        rungs = [r for r in out.get("rungs") or [] if isinstance(r, dict)]
        by_key = {r.get("key"): r.get("same_as") if r.get("same_as") in ids else f"idea-{slug(str(r.get('title')))}"
                  for r in rungs}
        lad = {"topic": topic, "topic_level": cap - 1, "cap": cap, "rungs": [
            {"id": by_key[r.get("key")], "title": r.get("title"), "statement": r.get("statement"), "level": r.get("level"),
             "branch": slug(str(r.get("branch") or "")), "prereqs": [by_key.get(k, k) for k in r.get("prereq_keys") or []]}
            for r in rungs]}
        return lad, review(lad)
    # The optional second model pass (flag missing basic prerequisites) is not built: add it behind a flag, off by
    # default, when ladders show such gaps.
    return _ask(jobs, jid, "climb_ladder", LADDER_SCHEMA, build, topic=topic, profile=profile_summary or "(none)",
                known=graph.candidates_text(known))


# ---------------------------------------------------------------- questions

def _choice(q, most: int) -> list[str]:
    """Problems of one multiple-choice item: its text, 2 to ``most`` options, the answer index, the explanation."""
    if not isinstance(q, dict):
        return ["not a question"]
    opts, ans, out = q.get("options"), q.get("answer"), []
    if not str(q.get("prompt") or "").strip():
        out.append("no question text")
    if not isinstance(opts, list) or not 2 <= len(opts) <= most or not all(isinstance(o, str) and o.strip() for o in opts):
        return out + [f"give 2 to {most} options"]
    if isinstance(ans, bool) or not isinstance(ans, int) or not 0 <= ans < len(opts):
        out.append(f"answer {ans!r} is not the index of an option")
    if not str(q.get("explanation") or "").strip():
        out.append("no explanation")
    return out


def check_question(q, level: float) -> list[str]:
    """Q1-Q5 by code, for a question at ``level`` (empty when it passes)."""
    out = _choice(q, 5)
    if not isinstance(q, dict):
        return out
    opts = [str(o) for o in q["options"]] if isinstance(q.get("options"), list) else []
    prompt = str(q.get("prompt") or "")
    if q.get("kind") not in KINDS:
        out.append("kind must be meaning, predict, why or compare (Q1)")
    if "=" in prompt and re.search(r"\d", prompt) and opts and all(_NUMBER.match(o) for o in opts):
        out.append("it only plugs numbers into a formula it gives (Q2)")
    text = " ".join([prompt, *opts])
    if level < PLAIN_BELOW and _SYMBOL.search(text):
        out.append(f"symbols at level {level:g}: use plain words and numbers (Q3)")
    if any(_ALL.search(o) or _IDK.match(o) for o in opts):
        out.append('no "all/none of the above" and no "I don\'t know" option (Q4, Q5)')
    if len(text.split()) > MAX_WORDS:
        out.append(f"too long to read and answer in 30 seconds: at most {MAX_WORDS} words (Q5)")
    return out


def _rung(ladder: dict, branch: str, level: float, exclude: list[str]) -> dict:
    """The idea a question at ``level`` tests: the branch's highest rung at or below ``ceil(level)``, not in
    ``exclude``. A level between k and k+1 tests the idea at k+1 in an easier form (a lower fraction is easier)."""
    top = math.ceil(level - 1e-9)
    rungs = [r for r in ladder["rungs"] if r["branch"] == branch and r["level"] <= top and r["id"] not in exclude]
    if not rungs:
        raise ValueError(f"no idea at level {level:g} in branch {branch!r}")
    return max(rungs, key=lambda r: r["level"])


def _form(level: float, idea_level: float) -> str:
    """How hard to ask the idea: full form at its own level, an easier form at a fractional level below it."""
    if level >= idea_level - 1e-9:
        return "full: ask the idea as it is"
    return (f"easier: level {level:g} is below the idea's level {idea_level:g}. Ask a simpler, more direct form "
            f"of the idea; the lower the level, the easier the question")


def questions(jobs: Jobs, jid: int, ladder: dict, branch: str, level: float, n: int,
              exclude: list[str] | None = None) -> list[dict]:
    """``n`` bank entries for one rung, at exactly the requested ``level`` (never rounded: ``climb.transition``
    issues a question only at the level it computes, up to float rounding). ``exclude`` holds idea ids not to test,
    such as the branch's ``floor_misses``, so another basic idea is asked after a miss at level 1."""
    level = climb._num(level, 1, ladder["cap"], "level")
    rung = _rung(ladder, branch, level, exclude or [])
    below = [r for r in ladder["rungs"] if r["level"] < level]

    def build(out: dict) -> tuple[list, list[str]]:
        qs = (out.get("questions") or [])[:n]
        problems = [f"question {i + 1}: {p}" for i, x in enumerate(qs) for p in check_question(x, level)]
        return qs, problems + ([f"give {n} questions, not {len(qs)}"] if len(qs) < n else [])
    qs = _ask(jobs, jid, "climb_questions", QUESTIONS_SCHEMA, build, topic=ladder["topic"], idea=rung["title"],
              statement=rung["statement"], level=f"{level:g}", n=n,
              plain="yes: plain words and numbers only, no symbols" if level < PLAIN_BELOW else "no",
              form=_form(level, rung["level"]),
              below="\n".join(f'- {r["title"]}: {r["statement"]}' for r in below) or "(none: this is the first rung)")
    bank = []
    for x in qs:
        x = mcq.shuffle(x)  # once, when stored
        bank.append({"id": f"q-{rung['id']}-{secrets.token_hex(3)}", "branch_id": branch, "idea_id": rung["id"],
                     "level": level, "option_count": len(x["options"]), "kind": x["kind"], "prompt": x["prompt"],
                     "options": x["options"], "answer": x["answer"], "explanation": x["explanation"]})
    return bank


# ---------------------------------------------------------------- guidance

def depth(wrong_choice, confidence: float | None) -> tuple[int, int, bool]:
    """(fewest steps, most steps, the first step is a counter-case) after a miss; 0 steps is one hint only."""
    if wrong_choice == IDK:
        return 0, 0, False
    if confidence is None:
        return 1, 2, False
    c = climb._num(confidence, 0, 1, "confidence")
    if c >= 0.9:   # Sure, Certain
        return 1, 3, True
    if c > 0.3:    # Coin flip, Fairly sure
        return 1, 2, False
    return 0, 0, False  # Doubtful, "I think it is wrong"


def _norm(s: str) -> str:
    return " ".join(str(s).lower().split()).rstrip(".")


def check_guidance(out: dict, question: dict, plan: tuple[int, int, bool], missing: list[str]) -> list[str]:
    """Problems of a guidance answer for ``plan`` (from ``depth``); empty when it passes."""
    lo, hi, counter = plan
    steps, hint = out.get("steps") or [], str(out.get("hint") or "").strip()
    opts, ans = question.get("options") or [], question.get("answer")
    right = _norm(opts[ans]) if isinstance(ans, int) and 0 <= ans < len(opts) else ""
    right = right if len(right) >= REVEAL_MIN else ""
    if hi == 0:
        problems = [] if hint and not steps else ["give one hint and no steps"]
        return problems + (["the hint gives away the answer"] if right and right in _norm(hint) else [])
    problems = [] if lo <= len(steps) <= hi else [f"give {lo} to {hi} steps, not {len(steps)}"]
    for i, s in enumerate(steps):
        problems += [f"step {i + 1}: {p}" for p in _choice(s, 3)]
        if not isinstance(s, dict):
            continue
        if missing and s.get("point") not in missing:
            problems.append(f"step {i + 1}: ask about one of the missing points")
        seen = _norm(" ".join([str(s.get("prompt")), *map(str, s.get("options") or []), str(s.get("explanation"))]))
        if right and i < len(steps) - 1 and right in seen:
            problems.append(f"step {i + 1} gives away the answer before the last step")
    if counter and steps and (not isinstance(steps[0], dict) or steps[0].get("kind") != "counter_case"):
        problems.append("the first step must show a concrete case where the wrong belief fails")
    return problems


def guidance(jobs: Jobs, jid: int, question: dict, wrong_choice, confidence: float | None,
             missing_points: list[str] | None = None) -> dict:
    """The guided sub-thread after a miss: ``{"hint", "steps"}``, one hint or small questions that lead the learner
    to the right answer. ``wrong_choice`` is the picked option index, ``IDK``, or None for an explain-back, where
    ``missing_points`` (the grader's missing list) choose what the steps ask."""
    plan = depth(wrong_choice, confidence)
    lo, hi, counter = plan
    missing = [str(m) for m in missing_points or []]
    opts = question.get("options") or []
    if wrong_choice == IDK:
        chose = "I don't know"
    elif wrong_choice is None:
        chose = "(an explanation in their own words)"
    elif isinstance(wrong_choice, int) and not isinstance(wrong_choice, bool) and 0 <= wrong_choice < len(opts):
        chose = opts[wrong_choice]
    else:
        raise ValueError(f"invalid wrong choice: {wrong_choice!r}")
    if hi == 0:
        how = "Give one hint only (`hint`) and no steps."
    elif counter:
        how = f"Give {lo} to {hi} steps. The first step (kind `counter_case`) shows a concrete case where their wrong belief fails."
    else:
        how = f"Give {lo} to {hi} steps."

    def build(out: dict) -> tuple[dict, list[str]]:
        steps = [mcq.shuffle(s) if isinstance(s, dict) else s for s in out.get("steps") or []]
        return {"hint": str(out.get("hint") or "").strip() if hi == 0 else "", "steps": steps if hi else []}, \
            check_guidance(out, question, plan, missing)
    ans = question.get("answer")
    return _ask(jobs, jid, "climb_guidance", GUIDANCE_SCHEMA, build, question=question.get("prompt", ""),
                options="\n".join(f"{i}) {o}" for i, o in enumerate(opts)) or "(none)",
                right=opts[ans] if isinstance(ans, int) and 0 <= ans < len(opts) else "(see the missing points)",
                chose=chose, confidence="not given" if confidence is None else f"{round(confidence * 100)} %",
                how=how, missing="\n".join(f"- {m}" for m in missing) or "(none)")
