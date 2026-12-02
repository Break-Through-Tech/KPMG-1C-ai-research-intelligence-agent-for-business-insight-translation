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
    assert "natural sentences" in sent["prompt"]
    assert sent["keep_alive"] == "30m"
    assert sent["options"]["num_predict"] == 280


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
