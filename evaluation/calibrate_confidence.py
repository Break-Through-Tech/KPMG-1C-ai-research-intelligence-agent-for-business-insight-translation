"""Fit and evaluate the confidence calibrator on labeled answers. No model calls.

Run from the repository root:

    python evaluation/calibrate_confidence.py

Inputs
  evaluation/confidence_labels.json   graded answers (human and AI-assisted reviews)
  evaluation/results/<run>.json       the answer runs those grades refer to; runs made with
                                      `run_answers.py --confidence-signals` carry token
                                      log-probabilities and a self-check, older runs only
                                      support the retrieval + source-check profile
Outputs
  evaluation/confidence_calibration.json    loaded automatically by notebooks/confidence.py
  evaluation/results/confidence_calibration.md  human-readable report

Method: each profile is an L2-regularised logistic regression on logit-transformed
signals (Platt scaling generalised to several signals). Reported metrics use
leave-one-out predictions, so every answer is scored by a model that never saw it.
The target is "the answer meets every checklist requirement" (grade 1).
"""

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "notebooks"))

import numpy as np  # noqa: E402

import app  # noqa: E402
import confidence as conf  # noqa: E402
from retrieval import RetrievedChunk  # noqa: E402

# Small candidate signal sets, fixed before looking at results. The live profile is
# chosen among them by leave-one-out log loss; a nested leave-one-out estimates
# how well that *selection procedure* generalises, so the reported metrics are
# not flattered by the choice.
LIVE_CANDIDATES = (
    ["token_certainty"],
    ["token_certainty", "self_check"],
    ["token_certainty", "min_token", "self_check"],
    ["token_certainty", "self_check", "cited_relevance"],
)
# Without model-side signals, retrieval and source checks did not separate correct
# from incorrect answers on the labeled set, so the honest estimate is the base rate.
FALLBACK = {"name": "base_rate", "label": "No model signals (base rate)", "features": [],
            "description": "Share of labeled answers that were fully correct. Used when token "
                           "probabilities and the self-check were not recorded; caps still apply."}
BASELINE_FEATURES = {
    "cited_relevance": "Source relevance (cited passages)",
    "top_relevance": "Source relevance (best passage)",
    "retrieval_margin": "Retrieval margin (top-1 vs top-2)",
    "token_certainty": "Mean token probability",
    "weakest_tokens": "Weakest 3 tokens",
    "min_token": "Lowest token probability",
    "citation_certainty": "Citation choice probability",
    "number_certainty": "Number token probability",
    "self_check": "Self-check P(True)",
    "verbalized": "Stated confidence (verbalized)",
    "source_checks": "Source checks",
}


def example_rows(labels_path: Path):
    """Features and binary targets for every labeled, non-abstaining answer."""
    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    rows, skipped = [], []
    cache = {}
    for label in labels["labels"]:
        run = label["run"]
        if run not in cache:
            cache[run] = json.loads((ROOT / "evaluation/results" / run).read_text(encoding="utf-8"))
        report = cache[run]
        record = next((row for row in report["answers"] if row["id"] == label["id"]), None)
        if record is None:
            skipped.append((run, label["id"], "missing answer"))
            continue
        signals = record.get("confidence_signals") or {}
        answer = signals.get("draft_answer") or record["answer"]
        passages = record["passages"]
        if passages and "rank" in passages[0]:
            chunks = [RetrievedChunk(**passage) for passage in passages]
        else:
            papers = report.get("benchmark", {}).get("papers") or json.loads(
                (ROOT / "evaluation/benchmark.json").read_text())["papers"]
            chunks = app.demo_chunks(record, papers)
        logits = signals.get("retrieval_logits")
        if logits is None:
            sidecar = ROOT / "evaluation/results/confidence" / run
            if sidecar.is_file():
                logits = json.loads(sidecar.read_text())["questions"].get(label["id"], {}).get("retrieval_logits")
        if logits is None:
            logits = conf.cross_encoder_logits(record["query"], chunks, allow_download=True)
        body = answer.split("\nEvidence:")[0]
        if conf.NONANSWER.search(body) and not conf.CITATION.search(body):
            skipped.append((run, label["id"], "abstention"))
            continue
        cited = {int(n) for n in conf.CITATION.findall(body)}
        check = signals.get("self_check_response")
        features = conf.feature_vector(
            conf.retrieval_signals(chunks, logits, cited),
            conf.generation_signals(conf.expand_logprobs(signals.get("logprobs"))),
            conf.parse_self_check({"response": check.get("response", ""),
                                   "logprobs": conf.expand_logprobs(check.get("logprobs"))}) if check else None,
            None,
            conf.evidence_signals(answer, chunks, record["query"]) if chunks else None,
        )
        rows.append({"run": run, "id": label["id"], "grade": label["grade"], "reviewer": label["reviewer"],
                     "y": 1 if label["grade"] == 1 else 0, "features": features})
    return labels, rows, skipped


def fit_logistic(X: np.ndarray, y: np.ndarray, l2: float = 1.0, iterations: int = 100):
    """Newton-Raphson for L2-regularised logistic regression (intercept unpenalised)."""
    n, d = X.shape
    A = np.hstack([np.ones((n, 1)), X])
    w = np.zeros(d + 1)
    penalty = np.eye(d + 1) * l2
    penalty[0, 0] = 0.0
    for _ in range(iterations):
        p = 1 / (1 + np.exp(-np.clip(A @ w, -35, 35)))
        gradient = A.T @ (p - y) + penalty @ w
        hessian = A.T @ (A * (p * (1 - p))[:, None]) + penalty + 1e-9 * np.eye(d + 1)
        step = np.linalg.solve(hessian, gradient)
        w -= step
        if np.max(np.abs(step)) < 1e-8:
            break
    return w


def design(rows, names, means=None, stds=None):
    raw = np.array([[conf.transform(name, row["features"][name]) for name in names] for row in rows], dtype=float)
    if means is None:
        means = raw.mean(axis=0)
        stds = raw.std(axis=0)
        stds[stds < 1e-9] = 1.0
    return (raw - means) / stds, means, stds


def predict(w, X):
    return 1 / (1 + np.exp(-np.clip(w[0] + X @ w[1:], -35, 35)))


def leave_one_out(rows, names, l2):
    y = np.array([row["y"] for row in rows], dtype=float)
    predictions = np.zeros(len(rows))
    for i in range(len(rows)):
        train = [row for j, row in enumerate(rows) if j != i]
        X, means, stds = design(train, names)
        w = fit_logistic(X, np.delete(y, i), l2)
        predictions[i] = predict(w, design([rows[i]], names, means, stds)[0])[0]
    return predictions, y


def auroc(scores, y):
    positives = [s for s, t in zip(scores, y) if t == 1]
    negatives = [s for s, t in zip(scores, y) if t == 0]
    if not positives or not negatives:
        return None
    wins = sum((p > q) + 0.5 * (p == q) for p in positives for q in negatives)
    return wins / (len(positives) * len(negatives))


def reliability(predictions, y, bins=5):
    table = []
    for b in range(bins):
        low, high = b / bins, (b + 1) / bins
        mask = (predictions >= low) & ((predictions < high) if b < bins - 1 else (predictions <= high))
        count = int(mask.sum())
        table.append({"low": low, "high": high, "count": count,
                      "mean_predicted": float(predictions[mask].mean()) if count else None,
                      "observed": float(y[mask].mean()) if count else None})
    return table


def metrics(predictions, y):
    predictions = np.asarray(predictions, dtype=float)
    y = np.asarray(y, dtype=float)
    eps = 1e-6
    bins = reliability(predictions, y)
    ece = sum(b["count"] * abs(b["mean_predicted"] - b["observed"]) for b in bins if b["count"]) / len(y)
    high = predictions >= conf.HIGH
    low = predictions < conf.MEDIUM
    return {
        "n": int(len(y)), "positives": int(y.sum()),
        "brier": float(np.mean((predictions - y) ** 2)),
        "log_loss": float(-np.mean(y * np.log(predictions + eps) + (1 - y) * np.log(1 - predictions + eps))),
        "ece": float(ece), "auroc": auroc(predictions.tolist(), y.tolist()),
        "base_rate": float(y.mean()),
        "brier_base_rate": float(np.mean((y.mean() - y) ** 2)),
        "high_tier_share": float(high.mean()), "high_tier_precision": float(y[high].mean()) if high.any() else None,
        "low_tier_share": float(low.mean()), "low_tier_error_rate": float(1 - y[low].mean()) if low.any() else None,
    }, bins


def log_loss(predictions, y):
    eps = 1e-6
    return float(-np.mean(y * np.log(predictions + eps) + (1 - y) * np.log(1 - predictions + eps)))


def select_features(rows, l2):
    """Pick the candidate set with the lowest leave-one-out log loss on `rows`."""
    scored = []
    for names in LIVE_CANDIDATES:
        predictions, y = leave_one_out(rows, names, l2)
        scored.append((log_loss(predictions, y), names, predictions))
    return min(scored, key=lambda item: item[0])


def nested_predictions(rows, l2):
    """Outer leave-one-out around the whole selection procedure."""
    y = np.array([row["y"] for row in rows], dtype=float)
    predictions = np.zeros(len(rows))
    for i in range(len(rows)):
        train = [row for j, row in enumerate(rows) if j != i]
        _, names, _ = select_features(train, l2)
        X, means, stds = design(train, names)
        w = fit_logistic(X, np.delete(y, i), l2)
        predictions[i] = predict(w, design([rows[i]], names, means, stds)[0])[0]
    return predictions, y


def describe_reviewers(rows):
    counts = {}
    for row in rows:
        counts[row["reviewer"]] = counts.get(row["reviewer"], 0) + 1
    names = {"human": "human-reviewed", "ai_assisted": "AI-assisted reviews"}
    return ", ".join(f"{count} {names.get(name, name)}" for name, count in sorted(counts.items()))


def main(args):
    labels, rows, skipped = example_rows(args.labels)
    profiles, baselines, candidates = [], [], []
    live_rows = [row for row in rows
                 if all(row["features"].get(name) is not None for names in LIVE_CANDIDATES for name in names)]
    if len(live_rows) >= 15 and len({row["y"] for row in live_rows}) == 2:
        for names in LIVE_CANDIDATES:
            predictions, y = leave_one_out(live_rows, names, args.l2)
            summary, _ = metrics(predictions, y)
            candidates.append({"features": names, "log_loss": log_loss(predictions, y), **summary})
        _, names, _ = select_features(live_rows, args.l2)
        predictions, y = nested_predictions(live_rows, args.l2)
        summary, bins = metrics(predictions, y)
        X, means, stds = design(live_rows, names)
        w = fit_logistic(X, y, args.l2)
        readable = ", ".join(BASELINE_FEATURES.get(name, name).lower() for name in names)
        profiles.append({"name": "live", "label": f"Live answers ({readable})",
                         "features": names,
                         "description": "Chosen among pre-registered signal sets by leave-one-out log loss; "
                                        "metrics are nested leave-one-out estimates.",
                         "intercept": float(w[0]), "coef": [float(v) for v in w[1:]],
                         "means": [float(v) for v in means], "stds": [float(v) for v in stds],
                         "l2": args.l2, "metrics": summary, "reliability": bins,
                         "label_source": describe_reviewers(live_rows),
                         "reviewers": sorted({row["reviewer"] for row in live_rows})})
        print(f"live {names}: n={summary['n']} brier={summary['brier']:.3f} "
              f"(base rate {summary['brier_base_rate']:.3f}) ece={summary['ece']:.3f} auroc={summary['auroc']}")
    y_all = np.array([row["y"] for row in rows], dtype=float)
    rate = float(y_all.mean())
    base_summary, base_bins = metrics(np.full(len(rows), rate), y_all)
    profiles.append({**FALLBACK, "intercept": conf.logit(rate), "coef": [], "means": [], "stds": [],
                     "l2": 0.0, "metrics": base_summary, "reliability": base_bins,
                     "label_source": describe_reviewers(rows),
                     "reviewers": sorted({row["reviewer"] for row in rows})})
    full_rows = [row for row in rows if row["features"].get("self_check") is not None]
    for name, label in BASELINE_FEATURES.items():
        usable = [row for row in full_rows if row["features"].get(name) is not None]
        if len(usable) < 10 or len({row["y"] for row in usable}) < 2:
            continue
        y = np.array([row["y"] for row in usable], dtype=float)
        raw = np.array([row["features"][name] for row in usable], dtype=float)
        calibrated, _ = leave_one_out(usable, [name], args.l2)
        baselines.append({"feature": name, "label": label, "n": len(usable),
                          "auroc": auroc(raw.tolist(), y.tolist()),
                          "brier_raw": float(np.mean((raw - y) ** 2)),
                          "brier_calibrated": float(np.mean((calibrated - y) ** 2)),
                          "mean_value": float(raw.mean())})
    # The uncalibrated weighted average, for comparison on the same answers.
    weighted = []
    for row in full_rows:
        components = conf.component_values(row["features"])
        weights = {key: weight for key, _, weight, _ in conf.COMPONENTS if components.get(key) is not None}
        weighted.append(sum(components[k] * w for k, w in weights.items()) / sum(weights.values()))
    if full_rows:
        y = np.array([row["y"] for row in full_rows], dtype=float)
        uncalibrated, _ = metrics(np.array(weighted), y)
    else:
        uncalibrated = None
    reviewers = labels["reviewers"]
    result = {
        "version": 1,
        "created": dt.date.today().isoformat(),
        "n": len(rows),
        "label_source": describe_reviewers(rows),
        "reviewers": reviewers,
        "rubric": labels["rubric"],
        "target": "Answer meets every checklist requirement (grade 1).",
        "thresholds": {"high": conf.HIGH, "medium": conf.MEDIUM},
        "profiles": profiles,
        "baselines": baselines,
        "uncalibrated_weighted_average": uncalibrated,
        "live_candidates": candidates,
        "skipped": [{"run": run, "id": qid, "reason": reason} for run, qid, reason in skipped],
    }
    args.output.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    args.report.write_text(markdown_report(result), encoding="utf-8")
    print(f"Wrote {args.output.relative_to(ROOT)} and {args.report.relative_to(ROOT)}")


def fmt(value, digits=3):
    return "—" if value is None else f"{value:.{digits}f}"


def markdown_report(result):
    lines = [
        "# Confidence calibration", "",
        f"Generated {result['created']} by `evaluation/calibrate_confidence.py`. "
        f"Labeled answers: **{result['n']}** ({result['label_source']}). Target: {result['target']}", "",
        "All metrics use leave-one-out predictions. Brier score is the mean squared error of the "
        "probability (lower is better; the RLCR calibration reward is its negative). ECE is the average gap "
        "between predicted and observed accuracy across five bins. AUROC is the chance a correct answer "
        "scores above an incorrect one (0.5 = no signal).", "",
        "## Calibrated profiles", "",
        "| Profile | Signals | n | Brier | Brier (always predict base rate) | ECE | AUROC | High-tier precision | Low-tier error rate |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for p in result["profiles"]:
        m = p["metrics"]
        lines.append(f"| {p['label']} | {', '.join(p['features'])} | {m['n']} | {fmt(m['brier'])} | "
                     f"{fmt(m['brier_base_rate'])} | {fmt(m['ece'])} | {fmt(m['auroc'])} | "
                     f"{fmt(m['high_tier_precision'], 2)} | {fmt(m['low_tier_error_rate'], 2)} |")
    if result.get("live_candidates"):
        lines += ["", "Candidate signal sets for the live profile (plain leave-one-out, before nesting):", "",
                  "| Signals | Log loss | Brier | AUROC |", "| --- | --- | --- | --- |"]
        for c in result["live_candidates"]:
            lines.append(f"| {', '.join(c['features'])} | {fmt(c['log_loss'])} | {fmt(c['brier'])} | {fmt(c['auroc'])} |")
    u = result.get("uncalibrated_weighted_average")
    if u:
        lines += ["", f"For comparison, the uncalibrated weighted average on the same live-signal answers: "
                      f"Brier {fmt(u['brier'])}, ECE {fmt(u['ece'])}, AUROC {fmt(u['auroc'])}."]
    lines += ["", "## Single signals", "",
              "| Signal | n | Mean value | AUROC | Brier as-is | Brier after Platt scaling |",
              "| --- | --- | --- | --- | --- | --- |"]
    for b in sorted(result["baselines"], key=lambda b: -(b["auroc"] or 0)):
        lines.append(f"| {b['label']} | {b['n']} | {fmt(b['mean_value'], 2)} | {fmt(b['auroc'])} | "
                     f"{fmt(b['brier_raw'])} | {fmt(b['brier_calibrated'])} |")
    for p in result["profiles"]:
        lines += ["", f"## Reliability: {p['label']}", "", "| Predicted range | Answers | Mean predicted | Observed correct |",
                  "| --- | --- | --- | --- |"]
        for b in p["reliability"]:
            lines.append(f"| {b['low']:.1f}–{b['high']:.1f} | {b['count']} | {fmt(b['mean_predicted'], 2)} | "
                         f"{fmt(b['observed'], 2)} |")
    lines += ["", "## Limitations", "",
              "- The labeled set is small and drawn from five papers; the calibrator should be refit as more "
              "answers are reviewed, especially live arXiv answers, which come from a different distribution.",
              "- AI-assisted labels are not human-verified. Spot-check `evaluation/confidence_labels.json`.",
              "- Calibration estimates how often answers *like this one* were fully correct. It does not verify "
              "any individual claim.", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--labels", type=Path, default=ROOT / "evaluation/confidence_labels.json")
    parser.add_argument("--output", type=Path, default=ROOT / "evaluation/confidence_calibration.json")
    parser.add_argument("--report", type=Path, default=ROOT / "evaluation/results/confidence_calibration.md")
    parser.add_argument("--l2", type=float, default=1.0, help="L2 penalty on standardised coefficients")
    main(parser.parse_args())
