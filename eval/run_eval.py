"""Offline eval harness — runs the golden question set through the agent and scores it.

Usage (from repo root):
    python -m eval.run_eval

Scoring: case-insensitive substring match. Expected answers are COMPUTED from the
snapshot under test (eval/golden_truth.py, 24.12) — a question passes if ANY of
them is found in the answer.
"""
import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from agent import run
from config import STEAM_ID
from data_layer.snapshot import load_frames
from eval.golden_truth import expected_for

# LLM answers can contain non-cp1252 chars (typographic dashes, accents); print UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

GOLDEN      = Path(__file__).parent / "golden_questions.json"
RESULTS_OUT = Path(__file__).parent / "last_run.json"


def _normalize(text: str) -> str:
    """Strip markdown/quotes, fold unicode dashes to '-', normalise whitespace."""
    text = re.sub(r"\*+", "", text)                 # **bold** / *italic*
    text = re.sub(r'["\']', "", text)               # straight and curly quotes
    text = re.sub(r"[‐-―−]", "-", text)  # ‑ – — − → ASCII hyphen
    return re.sub(r"\s+", " ", text).strip().lower()


def _score(expected: list[str], answer: str) -> bool:
    """Pass if any acceptable answer appears in `answer`. Strips markdown formatting
    from the answer first so **bold** text doesn't break substring matches."""
    answer_norm = _normalize(answer)
    return any(part in answer_norm for part in (_normalize(p) for p in expected) if part)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None,
                        help="Only run the first N questions (default: all)")
    parser.add_argument("--id", type=str, default=None,
                        help="Run a single question by ID, e.g. --id q08")
    args = parser.parse_args()

    questions = json.loads(GOLDEN.read_text())
    if args.id:
        questions = [q for q in questions if q["id"] == args.id]
        if not questions:
            print(f"No question found with id={args.id!r}")
            return
    elif args.limit:
        questions = questions[: args.limit]
    truth = expected_for(load_frames(STEAM_ID))       # the agent answers about STEAM_ID
    skipped = [q["id"] for q in questions if not truth.get(q["id"])]
    questions = [q for q in questions if truth.get(q["id"])]
    if skipped:
        print(f"Skipped (game not in this library): {', '.join(skipped)}")
    total = len(questions)
    passed    = 0
    records   = []

    print(f"Hundo eval — {total} questions\n")
    print(f"{'ID':<6} {'TYPE':<12} {'PASS?':<7} {'TIME':>5}s  QUESTION")
    print("-" * 85)

    for q in questions:
        qid      = q["id"]
        question = q["question"]
        expected = truth[qid]
        qtype    = q.get("type", "?")

        t0 = time.time()
        try:
            result  = run(question)
            answer  = result.get("answer") or ""
            retries = result.get("retries", 0)
            error   = result.get("last_error")
        except Exception as exc:
            answer  = ""
            retries = 0
            error   = str(exc)
        elapsed = round(time.time() - t0, 1)

        ok = _score(expected, answer)
        passed += int(ok)
        status = "PASS" if ok else "FAIL"

        print(f"{qid:<6} {qtype:<12} {status:<7} {elapsed:>5}s  {question[:55]}")
        if not ok:
            print(f"       expected : {', '.join(expected)[:80]}")
            print(f"       got      : {answer[:80]}")

        records.append({
            "id":        qid,
            "type":      qtype,
            "question":  question,
            "expected":  expected,
            "answer":    answer,
            "pass":      ok,
            "retries":   retries,
            "error":     error,
            "elapsed_s": elapsed,
        })

    print("-" * 85)
    rate = passed / total * 100
    print(f"\n  Score: {passed}/{total} passed  ({rate:.1f}%)\n")

    out = {
        "timestamp": datetime.now().isoformat(),
        "passed":    passed,
        "total":     total,
        "rate_pct":  round(rate, 1),
        "questions": records,
    }
    RESULTS_OUT.write_text(json.dumps(out, indent=2))
    print(f"  Full results saved -> {RESULTS_OUT}\n")


if __name__ == "__main__":
    main()
