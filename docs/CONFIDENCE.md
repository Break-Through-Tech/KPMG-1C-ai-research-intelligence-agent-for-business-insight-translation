# Confidence scores

Every answer in the research assistant now comes with a confidence score. It tells a KPMG reviewer how much checking the answer needs. A low score means: research the topic independently or ask a subject-matter expert.

The score is a review aid. It estimates how often answers *like this one* were fully correct in our labeled tests. It does not prove that a particular answer is right.

## How to read it

| Tier | Score | What the reviewer should do |
| --- | --- | --- |
| **High** | 75–100% | Likely reliable. Spot-check the cited passages before using it in client work. |
| **Medium** | 45–74% | Use with care. Verify the key claims and every number against the cited passages first. |
| **Low** | 0–44% | Do not rely on the answer. Research the topic independently or consult a subject-matter expert. The business recommendation is withheld. |
| **No answer** | — | The retrieved sources did not answer the question. Research it independently or consult an expert. If the sources still looked relevant, the panel says so, because the answer may be in those papers after all. |

Where it appears:

- **Browser UI** (`frontend_server.py`): a Confidence panel next to each brief, a tier tag under the title, and a banner for Medium, Low and No answer. In the answer text, words the model wrote with less than 50% probability are highlighted; hover over one to see the probability and the word the model nearly chose instead. Each source passage shows its relevance. The Evaluation page shows the calibration results.
- **Streamlit UI** (`app.py`): a coloured tier callout, a "Model confidence" metric and an expandable list of signals.
- **Exported brief**: a "Model Confidence" section.
- **Notebook**: `ask_llm(question, confidence=True)` prints a confidence report.

## What is measured

The assistant makes three decisions for each question. Each one gets its own measurement.

| Decision | Signal in the UI | How it is measured | Basis |
| --- | --- | --- | --- |
| Which passages to retrieve | **Source relevance** | The cross-encoder reranker (`ms-marco-MiniLM-L6-v2`) scores each (question, passage) pair. Its logit is turned into a probability with a sigmoid. Margin and entropy across passages are also recorded. | Max-probability, margin and entropy measures ("Useful Confidence Measures: Beyond the Max Score", Google Research) |
| Which passage supports each claim | **Citation choice** | The model's token probability for the passage number inside each `[n]` citation. | Token log-probabilities |
| What the answer says | **Answer certainty** | Length-normalised token probability, exp(mean log-probability), of the answer. The three weakest tokens and the lowest probability of any number are also recorded. Low-probability words are highlighted. | Token log-probabilities; SelfCheckGPT-style max(−log p) |
| Does the answer hold up? | **Self-check** | A second, short call asks the same local model whether the answer is supported. The score is the probability of the "Yes" token, not a number the model writes. | P(True), Kadavath et al. 2022 ([arXiv 2207.05221](https://arxiv.org/abs/2207.05221)) |
| Is the answer stable? | **Consistency** (optional, live only) | Three extra answers are sampled at temperature 0.8. The score is their agreement with the shown answer on cited passages, numbers and key words. | Self-consistency |
| Do the citations check out? | **Source checks** | The existing checks: citation coverage, plus verbatim quotes and numbers found in the cited passages. | Existing `answer_validation.py` |
| (shown, not scored) | **Model's stated confidence** | The 0–100 number the model writes in the self-check. Shown for transparency only. | Verbalized confidence; RLCR ([arXiv 2507.16806](https://arxiv.org/abs/2507.16806)) shows it needs calibration training to be trustworthy |

Token probabilities come from Ollama's `logprobs` option (tested with Ollama 0.35); older Ollama versions without it show these signals as not measured. Gemini returns no token probabilities, so for Gemini only relevance and source checks are measured.

## How the score is produced

1. **Calibration (Platt scaling).** `evaluation/calibrate_confidence.py` fits a logistic regression that maps signals to the probability that an answer meets every requirement in its checklist. Signals enter on the logit scale. The fitted model is saved in `evaluation/confidence_calibration.json` and loaded automatically.
2. **Choosing the signals.** Only a few small signal sets were allowed, and they were fixed in advance. The script picks the one with the lowest leave-one-out log loss. A nested leave-one-out estimates how well that whole selection step generalises, so the reported numbers are not flattered by the choice. On the current labels the winner is **mean token probability**. Adding the self-check or retrieval relevance did not improve held-out results. The UI marks the signals that feed the number as "in score".
3. **Fallback.** If token probabilities were not recorded (older saved runs, Gemini), the estimate falls back to the base rate: the share of labeled answers that were fully correct (72%). That is Medium. Retrieval relevance and source checks did not separate correct from incorrect answers on our labeled set, so they are not allowed to raise the score.
4. **Caps.** Some signals can only lower the score, whatever the calibrator says:
   - The answer failed source checks and only source matches are shown: at most 25%.
   - It cites passages that do not exist: at most 20%.
   - It has no citations, or the cited passages look unrelated (relevance under 10%): at most 40%.
   - Quotes or numbers are not in the cited passages, the self-check is under 25%, or the extra samples disagree: at most 60%.
   - The model was unsure about a number it stated (under 30%): at most 70%.
   - Only source checks were measured: at most 60%.
5. **"Which papers…" questions** return a list of search matches, not written prose. Their score is the mean relevance of the listed passages.

## Calibration results (November 30, 2026)

Labeled answers: 63 drafts from `qwen2.5:7b` and `llama3.2` on the 25 benchmark and 15 holdout questions (`evaluation/results/answers_confidence_*.json`), plus 16 answers from the October human review. Full report: [`evaluation/results/confidence_calibration.md`](../evaluation/results/confidence_calibration.md).

| Measure (nested leave-one-out, 63 answers) | Calibrated score | Fixed-weight average | Always predict the base rate |
| --- | --- | --- | --- |
| Brier score (lower is better) | **0.173** | 0.180 | 0.189 |
| AUROC (0.5 = no signal) | **0.70** | 0.67 | 0.50 |
| Fully correct among answers rated High | 84% | 84% | — |

Strongest single signals (AUROC): number-token probability 0.84 (only 35 answers contain numbers), lowest token probability 0.75, mean token probability 0.74, self-check 0.68, stated confidence 0.65, best-passage relevance 0.63, source checks 0.55.

## Limitations

- **Small sample.** 63 answers about five papers. The differences between the calibrated and fixed-weight scores are within noise. Refit as more answers are reviewed, especially live arXiv answers, which come from a different distribution.
- **AI-assisted labels.** The 63 new labels were assigned by Claude (an AI assistant) against `evaluation/answer_checklists_expanded.json` and have not been human-verified. Each label has a note in `evaluation/confidence_labels.json`, and a team member should spot-check them.
- **Omissions are hard to catch.** Token probabilities flag words the model hesitated over. They do not flag what the model left out. In tests, several incomplete but fluent answers still scored High.
- **The self-check is overconfident.** The local model often says "Yes" about its own wrong answers. That is why it can only lower the score.
- **Model-specific.** The calibration was fitted on `qwen2.5:7b` and `llama3.2`. Other models need new labeled runs.
- **RLCR training is not implemented.** RLCR fine-tunes a model with a calibration reward (correctness minus Brier score). This project uses frozen local models, so the prompt-based self-report is kept only as a displayed signal. The Brier score above is the same quantity RLCR rewards, so this setup could serve as its evaluation harness.

## Reproduce or refit

From the repository root, with Ollama running and the models pulled:

```bash
# 1. Generate answers with every confidence signal recorded (token logprobs, self-check, relevance).
python evaluation/run_answers.py --model qwen2.5:7b --confidence-signals \
  --retrieval evaluation/results/retrieval_ordered_frozen.json \
  --output evaluation/results/answers_confidence_qwen.json

# 2. Grade the answers in evaluation/confidence_labels.json (grade 1, 0.5 or 0, with a note).

# 3. Fit and evaluate the calibrator (no model calls).
python evaluation/calibrate_confidence.py

# 4. Precompute passage relevance for saved runs, so the UI needs no model.
python evaluation/score_saved_runs.py
```

`run_answers.py --confidence` (your original RLCR-style flag) asks the answering model for a self-reported "Confidence: NN%" line and stores it separately, so it never reaches the source checks.

## Files

| File | Purpose |
| --- | --- |
| `notebooks/confidence.py` | All signal extraction, calibration loading, caps and the report |
| `app.py` | `live_answer(..., trace=)`, `assess_live_confidence`, `saved_confidence`, Streamlit display |
| `frontend_server.py`, `frontend/` | API field `confidence`, per-source `relevance`, the opt-in `consistency` flag, and the UI |
| `evaluation/run_answers.py` | `--confidence-signals` and `--confidence` |
| `evaluation/calibrate_confidence.py` | Fitting and evaluation |
| `evaluation/score_saved_runs.py` | Relevance files in `evaluation/results/confidence/` |
| `evaluation/confidence_labels.json` | Graded answers and their provenance |
| `evaluation/confidence_calibration.json` | The fitted calibrator |
| `tests/test_confidence.py` | Unit and integration tests |
