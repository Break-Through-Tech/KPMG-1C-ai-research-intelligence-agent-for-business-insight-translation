# Research Intelligence frontend

This browser UI builds on Raghul's Streamlit persona and insight work and his browser preview. The chat is the main screen. The five-paper benchmark is kept as a separate set of examples and tests.

## Start with saved research

From the repository root, install the Python dependencies and run:

```bash
python -m pip install -r evaluation/requirements.txt
python frontend_server.py --port 8765
```

Open `http://127.0.0.1:8765`. This starts with the 25 recorded example answers and does not need Ollama.

For a shareable, saved-results preview, build the [GitHub Pages files](../docs/demo/) with `python scripts/build_pages_demo.py` from the repository root. Pages cannot run the live chat backend.

## Ask arXiv with the local model

For a step-by-step guide you can send to a reviewer, see [Try the live chat locally](../docs/try-it-locally.md).

Start the Ollama app, or run `ollama serve` in another terminal. Then install the evaluated model:

```bash
ollama pull qwen2.5:7b
```

Start the browser server in another terminal:

```bash
python frontend_server.py --port 8765 --arxiv
```

The chat starts in **Ask arXiv** mode. Each question searches arXiv's catalog, reads up to two top matching PDFs when available, ranks short passages, and asks local `llama3.2` for three plain-language paragraphs and cited takeaway bullets. Run `ollama pull llama3.2` before starting the chat. Qwen 2.5 7B remains selectable for a slower second draft. Recent searches and answers are cached locally for one day; downloaded PDFs remain cached. The UI links back to the original paper and shows verbatim excerpts and source checks. **Save** keeps a brief on this device across browser restarts; **Export** downloads Markdown. This path has been tried with individual live questions, but the five-paper and BEIR evaluation numbers do **not** measure its accuracy or recall across arXiv.

To rerun the fixed five-paper evaluation path instead, use `python frontend_server.py --port 8765 --live-root .`. The local server listens only on `127.0.0.1`; it has no account system and is meant for local review, not public hosting. The Gemini option remains in the Streamlit app and notebook, not this browser UI.

## Confidence score

Each brief shows a **Confidence** panel: a 0–100% estimate that the answer is fully correct, a tier (High, Medium, Low or No answer) and what the reviewer should do next. Low and No answer tell the team to research the topic independently or consult a subject-matter expert, and Low withholds the business recommendation. The panel lists the signals behind the score, including source relevance, citation choice, answer certainty from token probabilities, the self-check and source checks. Words the model was unsure about are highlighted in the answer. Tick **Consistency check** before asking a live question to also sample three extra answers; this is slower. The Evaluation page shows the calibration results. See [docs/CONFIDENCE.md](../docs/CONFIDENCE.md) for the method and its limits.

## What the evidence signal means

The older evidence breakdown (now under "Source-check breakdown" in the Confidence panel) combines retrieval, citation, quote and numeric, and source-diversity indicators. It is a reviewer aid, **not a calibrated probability that the answer is correct**. Missing saved retrieval scores are shown as missing, not invented. A warning can withhold a proposed business action while leaving the technical answer visible for inspection. Human reviewers still need to judge whether each claim follows from its cited passage and whether the proposed application is useful.

## Files and verification

`frontend_server.py` adapts the existing `app.py` helpers to a small same-origin HTTP API. `frontend/` contains plain HTML, CSS, and JavaScript; there is no build step or Node dependency. The server serves an explicit asset list, checks Host and Origin, limits request size, does not log questions, and escapes research text before HTML insertion.

```bash
python -m pytest -q
node --check frontend/app.js
```

The browser UI was checked at desktop size for saved-question navigation, source inspection, and live-answer flow. Evaluation details and limitations are in [`evaluation/results/branch_evaluation.md`](../evaluation/results/branch_evaluation.md).
