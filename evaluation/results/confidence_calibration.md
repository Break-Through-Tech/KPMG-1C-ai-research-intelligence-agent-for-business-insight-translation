# Confidence calibration

Generated 2026-11-30 by `evaluation/calibrate_confidence.py`. Labeled answers: **79** (63 AI-assisted reviews, 16 human-reviewed). Target: Answer meets every checklist requirement (grade 1).

All metrics use leave-one-out predictions. Brier score is the mean squared error of the probability (lower is better; the RLCR calibration reward is its negative). ECE is the average gap between predicted and observed accuracy across five bins. AUROC is the chance a correct answer scores above an incorrect one (0.5 = no signal).

## Calibrated profiles

| Profile | Signals | n | Brier | Brier (always predict base rate) | ECE | AUROC | High-tier precision | Low-tier error rate |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Live answers (mean token probability) | token_certainty | 63 | 0.173 | 0.189 | 0.137 | 0.703 | 0.84 | 0.33 |
| No model signals (base rate) |  | 79 | 0.201 | 0.201 | 0.000 | 0.500 | — | — |

Candidate signal sets for the live profile (plain leave-one-out, before nesting):

| Signals | Log loss | Brier | AUROC |
| --- | --- | --- | --- |
| token_certainty | 0.525 | 0.167 | 0.710 |
| token_certainty, self_check | 0.533 | 0.169 | 0.703 |
| token_certainty, min_token, self_check | 0.534 | 0.170 | 0.725 |
| token_certainty, self_check, cited_relevance | 0.550 | 0.172 | 0.694 |

For comparison, the uncalibrated weighted average on the same live-signal answers: Brier 0.180, ECE 0.059, AUROC 0.674.

## Single signals

| Signal | n | Mean value | AUROC | Brier as-is | Brier after Platt scaling |
| --- | --- | --- | --- | --- | --- |
| Number token probability | 35 | 0.88 | 0.838 | 0.181 | 0.177 |
| Lowest token probability | 63 | 0.41 | 0.747 | 0.279 | 0.175 |
| Mean token probability | 63 | 0.89 | 0.743 | 0.185 | 0.167 |
| Weakest 3 tokens | 63 | 0.50 | 0.701 | 0.235 | 0.182 |
| Self-check P(True) | 63 | 0.69 | 0.682 | 0.235 | 0.195 |
| Stated confidence (verbalized) | 63 | 0.84 | 0.654 | 0.194 | 0.194 |
| Source relevance (best passage) | 63 | 0.89 | 0.628 | 0.238 | 0.198 |
| Citation choice probability | 61 | 0.89 | 0.602 | 0.217 | 0.200 |
| Source relevance (cited passages) | 63 | 0.80 | 0.576 | 0.244 | 0.199 |
| Source checks | 63 | 0.92 | 0.551 | 0.252 | 0.203 |
| Retrieval margin (top-1 vs top-2) | 63 | 0.48 | 0.465 | 0.367 | 0.202 |

## Reliability: Live answers (mean token probability)

| Predicted range | Answers | Mean predicted | Observed correct |
| --- | --- | --- | --- |
| 0.0–0.2 | 0 | — | — |
| 0.2–0.4 | 3 | 0.33 | 0.67 |
| 0.4–0.6 | 6 | 0.52 | 0.00 |
| 0.6–0.8 | 28 | 0.70 | 0.82 |
| 0.8–1.0 | 26 | 0.89 | 0.85 |

## Reliability: No model signals (base rate)

| Predicted range | Answers | Mean predicted | Observed correct |
| --- | --- | --- | --- |
| 0.0–0.2 | 0 | — | — |
| 0.2–0.4 | 0 | — | — |
| 0.4–0.6 | 0 | — | — |
| 0.6–0.8 | 79 | 0.72 | 0.72 |
| 0.8–1.0 | 0 | — | — |

## Limitations

- The labeled set is small and drawn from five papers; the calibrator should be refit as more answers are reviewed, especially live arXiv answers, which come from a different distribution.
- AI-assisted labels are not human-verified. Spot-check `evaluation/confidence_labels.json`.
- Calibration estimates how often answers *like this one* were fully correct. It does not verify any individual claim.
