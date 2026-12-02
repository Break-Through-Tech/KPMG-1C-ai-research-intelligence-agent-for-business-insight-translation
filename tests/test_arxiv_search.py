"""Check arXiv provenance and live wiring without contacting the network."""

import threading
import json

import arxiv_search
import app
import frontend_server
from notebooks.retrieval import RetrievedChunk


FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>https://arxiv.org/abs/2401.12345v2</id>
    <title>Retrieval for Factual Answers</title>
    <summary>Retrieval supplies evidence for factual answers.</summary>
    <published>2024-01-20T00:00:00Z</published>
    <author><name>Researcher One</name></author><category term="cs.CL" />
  </entry>
  <entry><id>https://not-arxiv.example/abs/2401.99999</id>
    <title>Untrusted</title><summary>Wrong origin.</summary>
  </entry>
</feed>"""


def test_search_uses_arxiv_ids_and_broadens_only_when_needed(monkeypatch):
    calls = []

    def fake_request(url, limit):
        calls.append(url)
        return b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>' if len(calls) == 1 else FEED

    monkeypatch.setattr(arxiv_search, "request_bytes", fake_request)
    papers = arxiv_search.search_arxiv("How does retrieval improve factual answers?", 5)
    assert len(calls) == 2
    assert "AND" in calls[0] and "AND" in calls[1]
    assert len(papers) == 1
    assert papers[0].paper_id == "2401.12345"
    assert papers[0].authors == ["Researcher One"]
    assert papers[0].categories == ["cs.CL"]


def test_search_reuses_recent_results_without_another_arxiv_request(monkeypatch, tmp_path):
    calls = []
    def fake_request(url, limit):
        calls.append(url)
        return FEED
    monkeypatch.setattr(arxiv_search, "request_bytes", fake_request)
    first = arxiv_search.search_arxiv("How does retrieval improve factual answers?", 5, tmp_path)
    second = arxiv_search.search_arxiv("How does retrieval improve factual answers?", 5, tmp_path)
    assert first == second
    assert len(calls) == 1


def test_retriever_returns_citable_arxiv_passages(monkeypatch, tmp_path):
    papers = [
        arxiv_search.Paper("2401.12345", "Retrieval for Factual Answers",
                           "Retrieval supplies evidence for factual answers.", [], "2024-01-20", []),
        arxiv_search.Paper("2401.23456", "Factuality Benchmark",
                           "The benchmark tests factual answers with sources.", [], "2024-01-21", []),
    ]
    monkeypatch.setattr(arxiv_search, "search_arxiv", lambda *args: papers)
    retriever = arxiv_search.ArxivRetriever(tmp_path, pdf_papers=0)

    class Reranker:
        def predict(self, pairs, **kwargs):
            return [2.0, 1.0]

    retriever._reranker = Reranker()
    chunks = retriever.retrieve("How does retrieval support factual answers?", k=2, min_papers=2)
    assert [chunk.paper_id for chunk in chunks] == ["2401.12345", "2401.23456"]
    assert [chunk.rank for chunk in chunks] == [1, 2]
    assert all(chunk.section == "Abstract" for chunk in chunks)
    assert all(chunk.source_url.startswith("https://arxiv.org/abs/") for chunk in chunks)
    assert "[1]" in retriever.format_context(chunks)


def test_pdf_passages_stop_at_references_even_mid_page(monkeypatch):
    class Page:
        def __init__(self, text): self.text = text
        def extract_text(self): return self.text
    body = "Finding evidence for geodesics on curved surfaces requires a numerical method. " * 7
    reference = "\nReferences\n[1] Author, A. Geodesics. Journal 2020. " * 10
    class Reader:
        pages = [Page(body + reference), Page(reference)]
    monkeypatch.setattr(arxiv_search, "PdfReader", lambda _: Reader())
    paper = arxiv_search.Paper("2401.12345", "Geodesic Methods", "", [], "", [])
    chunks = arxiv_search.pdf_passages(b"unused", paper)
    assert chunks
    assert all("Author, A." not in chunk.text for chunk in chunks)
    assert all(chunk.section == "Page 1" for chunk in chunks)


def test_live_arxiv_turns_model_refusal_into_cited_source_overview(monkeypatch):
    chunk = RetrievedChunk(1, .8, "Retrieval supplies evidence for factual answers in the tested system.",
                           "2401.12345", "Retrieval for Factual Answers", "Abstract",
                           "https://arxiv.org/abs/2401.12345")
    class Retriever:
        def retrieve(self, *args, **kwargs): return [chunk]
        def format_context(self, chunks): return arxiv_search.ArxivRetriever.format_context(chunks)
        def format_focused_context(self, query, chunks): return self.format_context(chunks)
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps({"response": "The provided papers do not address this question."}).encode()
    sent = {}
    def generate(request, timeout):
        sent.update(json.loads(request.data))
        return Response()
    monkeypatch.setattr(app, "urlopen", generate)
    answer, chunks = app.live_answer(Retriever(), "How does retrieval help factual answers?",
                                     "Reviewer", arxiv_style=True)
    assert "I found papers that may help" in answer
    assert "Retrieval for Factual Answers [1]" in answer
    assert not app.answer_issues(answer, chunks)
    assert "exactly three paragraphs" in sent["prompt"]
    assert sent["keep_alive"] == "30m"
    assert sent["options"]["num_predict"] == 650


def test_live_arxiv_renders_three_paragraphs_and_cited_bullets(monkeypatch):
    chunk = RetrievedChunk(1, .8, "Retrieval supplies evidence for factual answers in the tested system.",
                           "2401.12345", "Retrieval for Factual Answers", "Abstract",
                           "https://arxiv.org/abs/2401.12345")
    class Retriever:
        def retrieve(self, *args, **kwargs): return [chunk]
        def format_context(self, chunks): return arxiv_search.ArxivRetriever.format_context(chunks)
        def format_focused_context(self, query, chunks): return self.format_context(chunks)
    structured = {"paragraphs": [
        {"sentences": [{"text": "Retrieval supplies evidence for factual answers.", "citation": 1},
                       {"text": "The tested system uses retrieved evidence.", "citation": 1}]},
        {"sentences": [{"text": "The passage describes factual answers.", "citation": 1},
                       {"text": "It links them to retrieval.", "citation": 1}]},
        {"sentences": [{"text": "The excerpt does not report a measured gain.", "citation": 1},
                       {"text": "The specific gain remains unverified here.", "citation": 1}]},
    ], "bullets": [{"text": "Retrieval supports factual answers", "citation": 1},
                   {"text": "The source is one paper", "citation": 1}]}
    class Response:
        def __init__(self, answer): self.answer = answer
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps({"response": self.answer}).encode()
    calls = []
    def generate(request, timeout):
        calls.append(json.loads(request.data))
        return Response(json.dumps(structured))
    monkeypatch.setattr(app, "urlopen", generate)
    answer, chunks = app.live_answer(Retriever(), "How does retrieval support factual answers?",
                                     "Reviewer", arxiv_style=True)
    assert len(calls) == 1
    assert calls[0]["format"]["properties"]["paragraphs"]["minItems"] == 3
    assert app.arxiv_answer_format_ok(answer)
    assert not app.answer_issues(answer, chunks)


def test_arxiv_context_prefers_question_specific_passages():
    chunks = [RetrievedChunk(number, .9, text, str(number), f"Paper {number}",
                             "Abstract", f"https://arxiv.org/abs/{number}")
              for number, text in enumerate((
                  "Faithfulness is estimated from answer statements.",
                  "Annotators compare answer faithfulness across two responses.",
                  "Retrieval augmented generation uses different chunking methods.",
                  "Faithfulness of the answer is studied in another domain.",
                  "Retrieval augmented generation uses paper metadata."), 1)]
    selected = app.arxiv_context_chunks("How is answer faithfulness evaluated in RAG?", chunks)
    assert [chunk.rank for chunk in selected] == [1, 2, 4]


def test_arxiv_context_keeps_dominant_paper_or_skips_unrelated_top_hit():
    def chunk(rank, score, paper, text):
        return RetrievedChunk(rank, score, text, paper, paper, "Abstract",
                              f"https://arxiv.org/abs/{paper}")
    faithfulness = [
        chunk(1, 1.0, "A", "The answer faithfulness method extracts statements."),
        chunk(2, .99, "A", "Human reviewers compare answer faithfulness."),
        chunk(3, .91, "B", "Retrieval augmented generation chunking."),
        chunk(4, .85, "C", "A second study examines answer faithfulness."),
    ]
    assert [row.rank for row in app.arxiv_context_chunks("How is answer faithfulness tested?", faithfulness)] == [1, 2]
    geodesics = [
        chunk(1, .99, "A", "Complex curves on a graph are studied."),
        chunk(2, .98, "B", "Geodesic curves on parametric surfaces are computed."),
        chunk(3, .97, "C", "Geodesic networks reconstruct surfaces."),
        chunk(4, .96, "D", "A geodesic distance field on curved surfaces is computed."),
    ]
    assert [row.rank for row in app.arxiv_context_chunks("How are geodesics computed on curved surfaces?", geodesics)] == [2, 3, 4]


def test_arxiv_overclaim_is_replaced_with_literal_source_sentence():
    chunk = RetrievedChunk(1, .9,
                           "To estimate faithfulness, we first use an LLM to extract a set of statements from the answer. "
                           "The LLM then determines if each statement can be inferred from the context.",
                           "2401.12345", "Faithfulness Evaluation", "Page 1",
                           "https://arxiv.org/abs/2401.12345")
    structured = {"paragraphs": [{"sentences": [
        {"text": "The method ensures future answers are perfectly faithful.", "citation": 1},
        {"text": "The LLM extracts statements from the answer.", "citation": 1},
    ]} for _ in range(3)], "bullets": [
        {"text": "The method guarantees accuracy.", "citation": 1},
        {"text": "The LLM checks the statements.", "citation": 1},
    ]}
    answer = app.render_arxiv_answer(json.dumps(structured), [chunk], "How is faithfulness estimated?")
    assert "ensures" not in answer and "guarantees" not in answer
    assert "To estimate faithfulness" in answer
    assert app.arxiv_answer_format_ok(answer)
    assert app.arxiv_claim_needs_quote("The score proves accuracy.", chunk.text)
    assert answer.count("The LLM extracts statements from the answer") == 1
    reviewer_source = "For faithfulness, the two annotators agreed in around 95% of cases."
    assert app.arxiv_claim_needs_quote(
        "The faithfulness score is calculated from annotator agreement.", reviewer_source)
    assert app.arxiv_claim_needs_quote(
        "The annotators agreed with the model's faithfulness judgments.", reviewer_source)
    assert app.arxiv_claim_needs_quote(
        "The exact details are not provided in the paper.", chunk.text)
    assert app.arxiv_claim_needs_quote(
        "The final score was calculated from these statements.",
        "The method extracts statements and verifies them. The final score,")


def test_live_server_uses_arxiv_retriever(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(frontend_server.app, "load_arxiv_retriever", lambda: sentinel)

    def answer(retriever, question, context, **kwargs):
        assert retriever is sentinel
        assert question == "A research question?"
        return (frontend_server.app.ABSTENTION, []), None

    monkeypatch.setattr(frontend_server.app, "try_live_answer", answer)
    result = frontend_server.make_insight(
        {"mode": "live", "question": "A research question?"},
        live_lock=threading.Lock(), arxiv_live=True,
    )
    assert result["scope"] == "arxiv"
    assert result["sources"] == []
    assert "## Sources" in result["markdown"]
    assert "Proposed business" not in result["markdown"]
