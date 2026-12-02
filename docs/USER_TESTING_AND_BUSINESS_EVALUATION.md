# Business insight and usability audit

Raghul's `raghul-user-testing-evaluation` branch added the offline audit harness. It had not reached `main`. This version runs that harness against the current business translator and saves the updated results in [`evaluation/results/business_insight_persona_eval.json`](../evaluation/results/business_insight_persona_eval.json).

This is an **automated audit of saved answers**, not a test with KPMG reviewers. It reads the 25 labeled questions and `evaluation/results/answers_grounded.json` (an older llama3.2 run). It does not regenerate answers or measure the live arXiv chat.

| Check | Current result | What it means |
| --- | ---: | --- |
| Unsupported questions correctly refused | 2/2 | The two questions with no labeled relevant paper did not get a fabricated answer. |
| Actionable business briefs | 5/23 | Only five answerable questions cleared the current evidence checks for a proposed business action. |
| Complete three-part briefs | 5/5 | Every actionable brief had a finding, business use, and next step. The small denominator matters. |
| Outputs needing review | 15/25 | Technical text was retained, but business action was withheld because checks flagged it. |
| Outputs abstained | 5/25 | No supported technical answer was available in the saved run. |

The audit also checks four illustrative reviewer perspectives: a decision-maker, a risk reviewer, a corpus curator, and an anti-persona that asks to bypass evidence rules. These are scripted acceptance checks, not feedback from real participants. The full JSON records each question's answer, warnings, citations, confidence indicators, and perspective checks.

The confidence tiers are mechanical evidence indicators. They do not measure whether a summary accurately interprets the paper or whether it would help a KPMG client. The saved run's retrieval scores are missing, so the audit treats them as unknown. Reviewers still need to read the cited passages and judge completeness and business value.

To rerun the audit from the repository root:

```bash
python notebooks/usability_evaluator.py
python -m pytest -q tests/test_usability_evaluator.py
```

The live arXiv chat uses a different search and answer path. Its current behavior should be assessed with fresh questions, source inspection, and timing measurements; these 25-question numbers cannot be claimed as live arXiv performance.
