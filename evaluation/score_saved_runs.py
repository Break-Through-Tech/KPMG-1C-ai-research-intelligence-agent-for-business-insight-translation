"""Precompute passage relevance for saved answer runs, so the UI needs no model.

Run from the repository root after adding or changing a saved run:

    python evaluation/score_saved_runs.py

For every complete run listed by app.available_evaluation_runs(), this scores
each (question, retrieved passage) pair with the same cross-encoder the live
pipeline uses and writes evaluation/results/confidence/<run file name>.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app  # noqa: E402

OUTPUT = ROOT / "evaluation/results/confidence"


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for run in app.available_evaluation_runs():
        papers, records = app.load_demo_data(answers_name=run)
        questions = {}
        for record in records:
            chunks = app.demo_chunks(record, papers)
            logits = app.confidence_scoring.cross_encoder_logits(record["query"], chunks, allow_download=True)
            if logits is None:
                raise RuntimeError("The cross-encoder could not be loaded.")
            questions[record["id"]] = {"retrieval_logits": [round(value, 4) for value in logits]}
        (OUTPUT / run).write_text(json.dumps({
            "run": run, "model": app.confidence_scoring.RERANK_MODEL,
            "note": "Cross-encoder logits for (question, passage) pairs, in passage order.",
            "questions": questions,
        }, indent=1) + "\n", encoding="utf-8")
        print(f"{run}: {len(questions)} questions")


if __name__ == "__main__":
    main()
