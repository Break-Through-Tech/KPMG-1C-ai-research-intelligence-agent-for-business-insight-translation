"""Confidence scoring: signal extraction, calibration, caps and UI contract. No models."""

import json
import math
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "notebooks"))

import confidence as conf  # noqa: E402
from answer_validation import ABSTENTION  # noqa: E402
from business_translator import format_structured_business_insight  # noqa: E402
from retrieval import RetrievedChunk  # noqa: E402

UNCALIBRATED = {"profiles": []}


def chunk(rank, text, paper="p1"):
    return RetrievedChunk(rank=rank, score=1.0, text=text, paper_id=paper, title=f"Paper {paper}",
                          section="Results", source_url=f"https://arxiv.org/abs/{paper}")


@pytest.fixture
def chunks():
    return [chunk(1, "Submissions that change the learning algorithm average 0.226 against 0.126 for the rest of the runs."),
            chunk(2, "The benchmark has ten frozen repositories covering ten training algorithm families.", "p2")]


def logprobs(pieces):
    """[(token, probability, [(alternative, probability), ...])] -> Ollama format."""
    return [{"token": token, "logprob": math.log(p),
             "top_logprobs": [{"token": token, "logprob": math.log(p)}]
             + [{"token": alt, "logprob": math.log(q)} for alt, q in alternatives]}
            for token, p, alternatives in pieces]


GOOD_ANSWER = ('Changed algorithms average 0.226 against 0.126 [1].\n\nEvidence:\n'
               '- "Submissions that change the learning algorithm average 0.226 against 0.126" [1]')


def test_numeric_helpers():
    assert conf.sigmoid(0) == 0.5 and conf.sigmoid(1000) == pytest.approx(1.0)
    assert sum(conf.softmax([1.0, 2.0, 3.0])) == pytest.approx(1.0)
    assert conf.normalized_entropy([0.5, 0.5]) == pytest.approx(1.0)
    assert conf.normalized_entropy([1.0]) == 0.0
    assert conf.logit(0.5) == pytest.approx(0.0)


def test_retrieval_signals_probabilities_margin_and_entropy(chunks):
    signals = conf.retrieval_signals(chunks, [4.0, -4.0], cited={1})
    assert signals["top_relevance"] == pytest.approx(conf.sigmoid(4.0))
    assert signals["cited_relevance"] == pytest.approx(conf.sigmoid(4.0))
    assert signals["margin"] > 0.99 and signals["entropy"] < 0.01
    assert [p["rank"] for p in signals["passages"]] == [1, 2]
    tied = conf.retrieval_signals(chunks, [2.0, 2.0], cited={1, 2})
    assert tied["margin"] == pytest.approx(0.0) and tied["entropy"] == pytest.approx(1.0)


@pytest.mark.parametrize("logits", [None, [1.0], [1.0, float("nan")]])
def test_retrieval_signals_missing_or_invalid(chunks, logits):
    assert conf.retrieval_signals(chunks, logits) is None


def test_generation_signals_flag_weak_numbers_citations_and_spans():
    raw = logprobs([("The", 0.99, []), (" value", 0.95, []), (" is", 0.97, []),
                    (" 0", 0.9, []), (".", 0.99, []), ("226", 0.3, [("126", 0.6)]),
                    (" [", 0.99, []), ("2", 0.6, [("1", 0.35)]), ("].", 0.99, [])])
    signals = conf.generation_signals(raw)
    assert signals["number_certainty"] == pytest.approx(0.3)
    assert signals["citation_certainty"] == pytest.approx(0.6)
    assert signals["min_token"] == pytest.approx(0.3)
    assert 0.3 < signals["token_certainty"] < 0.99
    assert signals["uncertain_spans"][0]["text"].startswith("0.226")
    assert signals["uncertain_spans"][0]["alternative"] == "126"


def test_generation_signals_skip_function_word_highlights():
    raw = logprobs([("•", 0.9, []), (" The", 0.2, [(" A", 0.5)]), (" result", 0.99, [])])
    signals = conf.generation_signals(raw)
    assert signals["uncertain_spans"] == []
    assert signals["low_token_share"] > 0  # still counted in the measured signals


def test_generation_signals_empty():
    assert conf.generation_signals(None) is None
    assert conf.generation_signals([{"token": ".", "logprob": 0.0}]) is None


def test_compact_logprobs_round_trip():
    raw = logprobs([("Yes", 0.8, [("No", 0.2)])])
    compact = conf.compact_logprobs(raw)
    assert compact[0][0] == "Yes" and len(compact[0][2]) == 2
    expanded = conf.expand_logprobs(compact)
    assert conf.generation_signals(expanded)["token_certainty"] == pytest.approx(0.8, abs=1e-3)


def test_parse_self_check_uses_token_probability_and_stated_number():
    response = {"response": "Supported: Yes\nConfidence: 90",
                "logprobs": logprobs([("Supported", 0.99, []), (":", 0.99, []),
                                      (" Yes", 0.6, [(" No", 0.3), (" yes", 0.1)])])}
    parsed = conf.parse_self_check(response)
    assert parsed["p_true"] == pytest.approx(0.7)
    assert parsed["verbalized"] == pytest.approx(0.9)
    assert parsed["p_true_source"] == "token probability"


def test_parse_self_check_text_fallback_and_garbage():
    assert conf.parse_self_check({"response": "Supported: No\nConfidence: 20%"})["p_true"] == 0.0
    assert conf.parse_self_check({"response": "I cannot tell."}) is None


def test_rlcr_style_self_report_round_trip():
    prompt = conf.add_confidence_instructions("Answer the question.")
    assert "Confidence: <number from 0 to 100>%" in prompt
    body, score = conf.split_confidence("The answer is 0.226 [1].\nConfidence: 80%")
    assert body == "The answer is 0.226 [1]." and score == pytest.approx(0.8)
    assert conf.split_confidence("No confidence line [1].") == ("No confidence line [1].", None)


def test_consistency_signals():
    same = conf.consistency_signals(GOOD_ANSWER, [GOOD_ANSWER, GOOD_ANSWER])
    assert same["agreement"] == pytest.approx(1.0) and same["samples"] == 2
    assert conf.consistency_signals(GOOD_ANSWER, [ABSTENTION])["agreement"] == 0.0
    assert conf.consistency_signals(GOOD_ANSWER, []) is None


def test_abstention_reports_no_answer_and_hints_at_relevant_sources(chunks):
    report = conf.build_report("Question?", ABSTENTION, chunks,
                               retrieval=conf.retrieval_signals(chunks, [5.0, -2.0]),
                               calibration=UNCALIBRATED)
    assert report.tier == "No answer" and report.score is None and report.percent is None
    assert "independently" in report.action
    assert "may be in these papers" in report.summary
    assert all(row["value"] is None for row in report.components if row["id"] != "retrieval")


def test_uncalibrated_weighted_average_and_score_inputs(chunks):
    report = conf.assess("Question?", GOOD_ANSWER, chunks, logits=[4.0, -1.0],
                         logprobs=logprobs([("Changed", 0.95, []), (" 0.226", 0.9, []), (" [", 0.99, []), ("1", 0.97, [])]),
                         self_check_response={"response": "Supported: Yes\nConfidence: 95"},
                         calibration=UNCALIBRATED)
    assert report.method["calibrated"] is False
    assert report.tier == "High" and 75 <= report.percent <= 100
    used = {row["id"] for row in report.components if row["in_score"]}
    assert {"retrieval", "wording", "self_check", "source_checks"} <= used
    assert report.self_reported == pytest.approx(0.95)
    json.dumps(report.to_dict(), allow_nan=False)


def test_caps_override_high_scores(chunks):
    retrieval = conf.retrieval_signals(chunks, [5.0, 5.0], cited={1})
    unknown = conf.build_report("Q?", "Claim [7].", chunks, retrieval=retrieval, calibration=UNCALIBRATED)
    assert unknown.tier == "Low" and unknown.score <= 0.2
    review = conf.build_report("Q?", "I could not verify a cited answer. Here are source matches to inspect:\n\nx",
                               chunks, retrieval=retrieval, calibration=UNCALIBRATED)
    assert review.tier == "Low" and any("failed source checks" in cap for cap in review.caps)
    doubt = conf.build_report("Q?", GOOD_ANSWER, chunks, retrieval=retrieval,
                              self_check={"p_true": 0.1, "verbalized": None}, calibration=UNCALIBRATED)
    assert doubt.score <= 0.6 and any("own audit" in cap for cap in doubt.caps)


def test_too_few_signals_cannot_be_high(chunks):
    only_checks = conf.build_report("Q?", GOOD_ANSWER, chunks, calibration=UNCALIBRATED)
    assert only_checks.tier == "Medium" and only_checks.score <= 0.6
    no_model = conf.build_report("Q?", GOOD_ANSWER, chunks, calibration=UNCALIBRATED,
                                 retrieval=conf.retrieval_signals(chunks, [6.0, 6.0], cited={1}))
    assert no_model.score <= 0.74


def test_calibrated_profile_and_base_rate_fallback(chunks):
    calibration = {"n": 10, "label_source": "test labels", "thresholds": {"high": 0.75, "medium": 0.45},
                   "profiles": [
                       {"name": "live", "label": "Live", "features": ["token_certainty"], "intercept": 0.0,
                        "coef": [2.0], "means": [0.0], "stds": [1.0], "metrics": {"n": 10, "brier": 0.1}},
                       {"name": "base_rate", "label": "Base", "features": [], "intercept": conf.logit(0.7),
                        "coef": [], "means": [], "stds": [], "metrics": {"n": 12}}]}
    live = conf.build_report("Q?", GOOD_ANSWER, chunks, calibration=calibration,
                             generation={"token_certainty": 0.95, "uncertain_spans": []})
    assert live.method["calibrated"] and live.method["profile"] == "live"
    assert live.score == pytest.approx(conf.sigmoid(2.0 * conf.logit(0.95)), abs=1e-6)
    assert [row["id"] for row in live.components if row["in_score"]] == ["wording"]
    base = conf.build_report("Q?", GOOD_ANSWER, chunks, calibration=calibration,
                             retrieval=conf.retrieval_signals(chunks, [3.0, 3.0], cited={1}))
    assert base.method["profile"] == "base_rate" and base.score == pytest.approx(0.7)
    assert "not recorded" in base.method["note"]


def test_paper_list_confidence_is_retrieval_relevance(chunks):
    answer = 'Top matching papers (check the excerpts for relevance):\n- Paper p1 [1]\n\nEvidence:\n- "Submissions that change the learning algorithm average" [1]'
    report = conf.build_report("Which papers discuss algorithms?", answer, chunks, calibration=UNCALIBRATED,
                               retrieval=conf.retrieval_signals(chunks, [3.0, -3.0], cited={1}))
    assert report.method["kind"] == "retrieval relevance"
    assert report.score == pytest.approx(conf.sigmoid(3.0))


def test_low_confidence_withholds_business_action(chunks):
    report = {"tier": "Low", "percent": 30}
    insight = format_structured_business_insight("How do submissions compare?", GOOD_ANSWER, chunks,
                                                 model_confidence=report)
    assert any("Low model confidence (30%)" in warning for warning in insight.validation_warnings)
    assert "No business action recommended" in insight.what_kpmg_could_consider


def test_saved_calibration_file_is_valid_and_documented():
    data = conf.load_calibration()
    assert data is not None, "Run evaluation/calibrate_confidence.py"
    assert data["profiles"][-1]["features"] == []  # base-rate fallback always applies
    for profile in data["profiles"]:
        assert len(profile["coef"]) == len(profile["features"]) == len(profile["means"])
        assert 0 <= profile["metrics"]["brier"] <= 1
    assert "ai-assisted" in data["label_source"].lower()


# --- Integration with the app and the browser API ---------------------------------

import app  # noqa: E402
import frontend_server  # noqa: E402


def test_saved_confidence_run_reports_signals_without_models(monkeypatch):
    monkeypatch.setattr(conf, "cross_encoder_logits", lambda *a, **k: pytest.fail("Model loaded"))
    result = frontend_server.make_insight({"id": "q03", "run": "answers_confidence_qwen.json"})
    report = result["confidence"]
    assert report["tier"] in {"High", "Medium", "Low"}
    values = {row["id"]: row["value"] for row in report["components"]}
    assert values["retrieval"] is not None and values["wording"] is not None and values["self_check"] is not None
    assert all(isinstance(source["relevance"], float) for source in result["sources"])
    assert "## Model Confidence" in result["markdown"]
    json.dumps(result, allow_nan=False)


def test_saved_run_without_signals_is_honest_about_missing_measurements():
    result = frontend_server.make_insight({"id": "q03", "run": "answers_grounded.json"})
    notes = {row["id"]: row["note"] for row in result["confidence"]["components"]}
    assert "Not recorded" in notes["self_check"]
    assert result["confidence"]["tier"] != "High"


def test_bootstrap_exposes_calibration_summary():
    calibration = frontend_server.bootstrap()["calibration"]
    assert calibration["calibrated"] is True
    assert calibration["profiles"] and "reliability" in calibration["profiles"][0]


def test_live_answer_records_trace_and_confidence(monkeypatch):
    passage = chunk(1, "Submissions that change the learning algorithm average 0.226 against 0.126 for the rest.")

    class Retriever:
        def retrieve(self, *args, **kwargs):
            return [passage]

        def format_context(self, results):
            return "[1] " + results[0].text

    calls = []

    def generate(prompt, model, options, top_logprobs=5, timeout=180):
        calls.append((prompt, options))
        if prompt.startswith("You are auditing"):
            return {"response": "Supported: Yes\nConfidence: 90",
                    "logprobs": logprobs([("Supported", 0.99, []), (":", 0.99, []), (" Yes", 0.9, [(" No", 0.1)])])}
        return {"response": "They average 0.226 against 0.126 [1].",
                "logprobs": logprobs([("They", 0.9, []), (" average", 0.9, []), (" 0.226", 0.8, []),
                                      (" against", 0.9, []), (" 0.126", 0.85, []), (" [", 0.99, []),
                                      ("1", 0.95, []), ("].", 0.99, [])])}

    monkeypatch.setattr(app, "ollama_generate", generate)
    monkeypatch.setattr(conf, "cross_encoder_logits", lambda question, chunks, **k: [3.0] * len(chunks))
    trace = {}
    answer, chunks = app.live_answer(Retriever(), "What do the submissions average?", "Reviewer", trace=trace)
    assert trace["kind"] == "answer" and trace["logprobs"] and trace["context"]
    report = app.assess_live_confidence("What do the submissions average?", answer, chunks, trace, consistency_samples=2)
    assert report.features["self_check"] == pytest.approx(0.9)
    assert report.features["consistency"] == pytest.approx(1.0)
    assert len(calls) == 4  # answer, self-check, two consistency samples
    assert all(options["temperature"] == 0.8 for _, options in calls[2:])


def test_live_self_check_failure_degrades_gracefully(monkeypatch):
    def fail(*args, **kwargs):
        raise ConnectionError("Ollama down")

    monkeypatch.setattr(app, "ollama_generate", fail)
    monkeypatch.setattr(conf, "cross_encoder_logits", lambda *a, **k: None)
    passage = chunk(1, "Submissions that change the learning algorithm average 0.226 against 0.126 for the rest.")
    trace = {"kind": "answer", "model": "qwen2.5:7b", "draft": GOOD_ANSWER, "logprobs": None,
             "prompt": "p", "context": "c"}
    report = app.assess_live_confidence("Q?", GOOD_ANSWER, [passage], trace)
    notes = {row["id"]: row["note"] for row in report.components}
    assert "failed" in notes["self_check"] and "unavailable" in notes["retrieval"]


def test_live_api_rejects_non_boolean_consistency(tmp_path):
    import threading
    with pytest.raises(ValueError):
        frontend_server.make_insight({"mode": "live", "question": "Q?", "consistency": "yes"},
                                     tmp_path, threading.Lock())


def test_uncertain_span_does_not_swallow_previous_word():
    raw = logprobs([("The", 0.99, []), (" the", 0.95, []), (" value", 0.2, [(" price", 0.7)]), (" rose", 0.99, [])])
    spans = conf.generation_signals(raw)["uncertain_spans"]
    assert [span["text"] for span in spans] == ["value"]


def test_arxiv_style_answer_records_trace_for_confidence(monkeypatch):
    """The arXiv brief format (structured JSON) and confidence scoring work together."""
    passage = chunk(1, "Retrieval supplies evidence for factual answers in the tested system.")

    class Retriever:
        def retrieve(self, *args, **kwargs):
            return [passage]

        def format_context(self, results):
            return "[1] " + results[0].text

        def format_focused_context(self, query, results):
            return self.format_context(results)

    sentence = lambda text: {"text": text, "citation": 1}  # noqa: E731
    structured = {"paragraphs": [
        {"sentences": [sentence("Retrieval supplies evidence for factual answers."),
                       sentence("The tested system uses retrieved evidence.")]},
        {"sentences": [sentence("The passage describes factual answers."),
                       sentence("It links them to retrieval.")]},
        {"sentences": [sentence("The excerpt does not report a measured gain."),
                       sentence("The specific gain remains unverified here.")]},
    ], "bullets": [sentence("Retrieval supports factual answers"), sentence("The source is one paper")]}
    calls = []

    def generate(prompt, model, options, top_logprobs=5, timeout=180, schema=None):
        calls.append({"prompt": prompt, "options": options, "schema": schema})
        if prompt.startswith("You are auditing"):
            return {"response": "Supported: Yes",
                    "logprobs": logprobs([("Supported", 0.99, []), (":", 0.99, []), (" Yes", 0.9, [(" No", 0.1)])])}
        return {"response": json.dumps(structured), "logprobs": logprobs([("{", 0.99, [])])}

    monkeypatch.setattr(app, "ollama_generate", generate)
    monkeypatch.setattr(conf, "cross_encoder_logits", lambda question, chunks, **k: [3.0] * len(chunks))
    trace = {}
    answer, chunks = app.live_answer(Retriever(), "How does retrieval support factual answers?",
                                     "Reviewer", arxiv_style=True, trace=trace)
    assert app.arxiv_answer_format_ok(answer)
    assert trace["kind"] == "answer" and trace["schema"] is not None
    assert calls[0]["schema"] is not None and calls[0]["options"]["num_predict"] == 650
    report = app.assess_live_confidence("How does retrieval support factual answers?", answer, chunks,
                                        trace, consistency_samples=1)
    assert report.features["self_check"] == pytest.approx(0.9)
    sample_call = calls[-1]
    assert sample_call["schema"] is not None and sample_call["options"]["temperature"] == 0.8
    assert report.features.get("consistency") is not None  # sampled answer was rendered and compared
