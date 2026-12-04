"""Latency benchmark of climb generation (SPEC §55): one scripted climb per strategy, timed.

    python scripts/climb_benchmark.py            # offline: the fake runner, checks the plumbing only
    python scripts/climb_benchmark.py --live     # the routes configured in your workspace (real model calls)

Strategies: (A) a batch of questions per rung, made ahead of time; (B) while the learner thinks, the next question
for both outcomes (advance and miss). Per interaction it measures the wait for the next question and for a guidance
sub-thread (the learner's thinking time is not counted), and the total generation time of the climb: every job from
enqueue to end, so queue time, the ask-again of a rejected answer and discarded prefetch work count too. Budgets:
next question 5 s, guidance 10 s, total 120 s. A failed job (an unavailable provider too) fails the strategy. The
exit code is 1 when any budget or job fails. Never run --live in tests or CI.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from dsc import climb  # noqa: E402
from dsc.climb_gen import IDK  # noqa: E402
from dsc.db import DB, loads, workspace  # noqa: E402
from dsc.jobs import Jobs  # noqa: E402
from dsc.providers import ProviderError, run_with_fallback  # noqa: E402
from dsc.seed import init_empty  # noqa: E402

NEXT_BUDGET, GUIDE_BUDGET, TOTAL_BUDGET = 5.0, 10.0, 120.0
TOPIC = "Linear combinations of vectors"
SCRIPT = ("right", "right", "miss", "right", "idk", "miss")  # the scripted learner's answers, in turn
BATCH = 2  # strategy A: questions per rung (a rung may be asked twice after a guess)

# Offline answers of the fake runner: one branch, levels 1 to 3, plain questions that pass every check.
LADDER = {"topic_level": 2, "rungs": [
    {"key": "add", "title": "Adding amounts", "statement": "Amounts add up to a total.", "level": 1, "branch": "main",
     "prereq_keys": [], "same_as": ""},
    {"key": "arrow", "title": "Arrows as steps", "statement": "An arrow is a step with a length and a direction.",
     "level": 2, "branch": "main", "prereq_keys": ["add"], "same_as": ""},
    {"key": "mix", "title": "Mixing arrows", "statement": "Scaled arrows added tip to tail reach new points.",
     "level": 3, "branch": "main", "prereq_keys": ["arrow"], "same_as": ""}]}
QUESTION = {"kind": "predict", "prompt": "You add 2 points to every score in a list. What happens to the average?",
            "options": ["It goes up by 2", "It stays the same", "It doubles"],
            "explanation": "Every score moves up by 2, so the middle moves up by 2.", "answer": 0}
STEPS = [{"kind": "counter_case", "point": "", "prompt": "Scores 1 and 3 both get 2 more. What is their new average?",
          "options": ["4", "2"], "explanation": "3 and 5 have the average 4.", "answer": 0},
         {"kind": "step", "point": "", "prompt": "So when every score moves up, what does the average do?",
          "options": ["It moves up the same amount", "It stays where it was"],
          "explanation": "The average moves with the scores.", "answer": 0}]


def offline(call):
    props = call.schema["properties"]
    if "rungs" in props:
        return LADDER
    if "questions" in props:
        return {"questions": [QUESTION] * 5}
    if "one hint only" in call.prompt:
        return {"hint": "Look at what happens to each single score.", "steps": []}
    return {"hint": "", "steps": STEPS}


def strict(route, call, cwd):
    """The configured provider only: a fallback to another provider measures another route, so it fails."""
    out, used = run_with_fallback(route, call, cwd)
    if used != route["provider"]:
        raise ProviderError(f"{route['provider']} was unavailable ({used} answered)")
    return out, used


class Run:
    """Jobs on 3 workers, like the app's pool; each job is timed from enqueue to end."""

    def __init__(self, jobs: Jobs, pool: ThreadPoolExecutor):
        self.jobs, self.pool, self.spans = jobs, pool, []

    def submit(self, kind: str, **data) -> Future:
        span = [time.monotonic(), None]
        fut = self.pool.submit(self.jobs.enqueue, kind, kind, data)
        fut.add_done_callback(lambda _f: span.__setitem__(1, time.monotonic()))
        self.spans.append(span)
        return fut

    def output(self, fut: Future) -> dict:
        row = self.jobs.db.one("SELECT kind, status, output, error FROM jobs WHERE id=?", (fut.result(),))
        if row["status"] != "done":
            raise RuntimeError(f"{row['kind']} failed: {row['error']}")
        return loads(row["output"], {})


def climb_once(run: Run, strategy: str, think: float) -> dict:
    """One scripted climb; returns the waits and the question jobs whose questions were never asked."""
    lad = run.output(run.submit("climb_ladder", topic=TOPIC, profile=""))
    branches = sorted({r["branch"] for r in lad["rungs"]})
    s = climb.start(lad["topic_level"], {b: 1 for b in branches})
    bank, flight, waits, guides = [], [], [], []  # flight: [branch, level, future, harvested, entry ids]

    def ask(bid, level, n):
        flight.append([bid, level, run.submit("climb_questions", ladder=lad, branch=bid, level=level, n=n), False, []])

    def harvest(f):
        if not f[3]:
            f[3], f[4] = True, [q["id"] for q in run.output(f[2])["bank"]]
            bank.extend(run.output(f[2])["bank"])

    def covered(bid, level):
        return any(q["branch_id"] == bid and climb._same_level(q["level"], level) and q["id"] not in s["used"]
                   for q in bank) or any(f[0] == bid and climb._same_level(f[1], level) and not f[3] for f in flight)

    def target(state):
        active = [b for b in branches if state["branches"][b]["status"] == "active"]
        return (active[0], state["branches"][active[0]]["request"]) if active else None

    if strategy == "A":
        for b in branches:
            for lv in sorted({float(r["level"]) for r in lad["rungs"] if r["branch"] == b}):
                ask(b, lv, BATCH)
    turn = 0
    while (t := target(s)) and s["count"] < climb.LIMIT:
        start = time.monotonic()
        for f in flight:
            if f[2].done():
                harvest(f)
        if not covered(*t):
            ask(*t, BATCH if strategy == "A" else 1)
        for f in flight:
            if f[0] == t[0] and climb._same_level(f[1], t[1]):
                harvest(f)
        s = climb.transition(s, {"kind": "next", "branch": t[0]}, bank)
        waits.append(time.monotonic() - start)
        qid = s["pending"]
        if qid is None:
            continue
        q = next(x for x in bank if x["id"] == qid)
        how = SCRIPT[turn % len(SCRIPT)]
        turn += 1
        answer = {"kind": "answer", "id": qid, "correct": True if how == "right" else None if how == "idk" else False,
                  "confidence": None if how == "idk" else 0.9}
        if strategy == "B":
            for hyp in (True, False):  # advance and miss
                nxt = target(climb.transition(s, {**answer, "correct": hyp, "confidence": 0.9}, bank))
                if nxt and not covered(*nxt):
                    ask(*nxt, 1)
        time.sleep(think)
        s = climb.transition(s, answer, bank)
        if how != "right":
            start = time.monotonic()
            run.output(run.submit("climb_guidance", question=q, wrong_choice=IDK if how == "idk" else
                                  (q["answer"] + 1) % q["option_count"], confidence=answer["confidence"]))
            guides.append(time.monotonic() - start)
    for f in flight:
        harvest(f)  # a failed prefetch is a provider failure too
    unused = sum(1 for f in flight if not set(f[4]) & set(s["used"]))
    return {"next": waits, "guide": guides, "asked": s["count"], "discarded": unused}


def benchmark(runner, routes: list[dict] | None = None, think: float = 0.0) -> list[dict]:
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DSC_WORKSPACE"] = tmp
        db = DB(Path(tmp) / "study.db")
        init_empty(db)
        for r in routes or []:
            db.x("UPDATE routes SET provider=?, model=? WHERE role=?", (r["provider"], r["model"], r["role"]))
        for strategy in ("A", "B"):
            jobs = Jobs(db, runner=runner, inline=True)
            res = {"strategy": strategy, "error": None, "next": [], "guide": [], "asked": 0, "discarded": 0}
            with ThreadPoolExecutor(max_workers=3) as pool:
                run = Run(jobs, pool)
                try:
                    res.update(climb_once(run, strategy, think))
                except Exception as e:  # noqa: BLE001 - every failure is reported, never passed
                    res["error"] = str(e)[:300]
            res["total"] = sum(end - begin for begin, end in run.spans)
            res["jobs"] = len(run.spans)
            res["ok"] = res["error"] is None and res["asked"] > 0 and max(res["next"], default=0) <= NEXT_BUDGET \
                and max(res["guide"], default=0) <= GUIDE_BUDGET and res["total"] <= TOTAL_BUDGET
            results.append(res)
        db.conn.close()
    return results


def report(results: list[dict]) -> str:
    names = {"A": "A: a batch per rung ahead", "B": "B: prefetch both outcomes"}
    lines = [f"Budgets: next question <= {NEXT_BUDGET:g} s, guidance <= {GUIDE_BUDGET:g} s, total <= {TOTAL_BUDGET:g} s"]
    for r in results:
        lines.append(f"{names[r['strategy']]}: {'PASS' if r['ok'] else 'FAIL'}; {r['asked']} questions; next question max "
                     f"{max(r['next'], default=0):.2f} s; guidance max {max(r['guide'], default=0):.2f} s; total generation "
                     f"{r['total']:.2f} s in {r['jobs']} jobs ({r['discarded']} question jobs discarded)"
                     + (f"; error: {r['error']}" if r["error"] else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="call the routes configured in your workspace")
    ap.add_argument("--think", type=float, default=10.0, help="seconds the scripted learner thinks (live only)")
    args = ap.parse_args(argv)
    if args.live:
        routes = DB(workspace() / "study.db").q("SELECT role, provider, model FROM routes")
        results = benchmark(strict, routes, args.think)
    else:
        from fake_runner import FakeRunner
        runner = FakeRunner()
        runner.responses["Climb"] = offline
        results = benchmark(runner)
    print(report(results))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
