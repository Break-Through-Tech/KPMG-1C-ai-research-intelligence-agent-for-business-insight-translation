"""Streamlit research review UI with a model-free saved-benchmark fallback.

Run from the repository root: streamlit run app.py
Importing helpers neither imports Streamlit nor initializes models or services.
"""

import json
import hashlib
import math
import os
import sys
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "notebooks"))

from answer_validation import ABSTENTION, NONANSWER, answer_issues, attach_evidence, paper_search_answer
from business_translator import (
    KPMG_COLLECTION_AREAS, format_structured_business_insight,
    export_executive_brief_markdown, infer_collection_area, recommend_min_papers, reformat_prompt,
)
from personas import selectable_personas
from retrieval import (
    ResearchRetriever, RetrievedChunk, asks_which_papers, load_paper_metadata,
    needs_focused_context,
)

OLLAMA_HOST = "http://127.0.0.1:11434"
MODEL = "qwen2.5:7b"
MODELS = ("qwen2.5:7b", "llama3.2", "gemini-1.5-flash")


def available_evaluation_runs(root: Path = ROOT) -> list[str]:
    """List complete saved runs, with the newest evaluated path first."""
    try:
        benchmark = json.loads((root / "evaluation/benchmark.json").read_text(encoding="utf-8"))
        expected = {row["id"]: row["query"] for row in benchmark["queries"]}
        if len(expected) != len(benchmark["queries"]):
            return []
    except (OSError, ValueError, KeyError, TypeError):
        return []
    complete = []
    for path in (root / "evaluation/results").glob("answers*.json"):
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))["answers"]
            if (len(rows) == len(expected)
                    and {row["id"]: row["query"] for row in rows} == expected
                    and all(isinstance(row.get("answer"), str)
                            and isinstance(row.get("passages"), list) for row in rows)):
                complete.append(path.name)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    preferred = ("answers_after_parser_integrated.json", "answers_qwen_branch_final.json",
                 "answers_grounded.json")
    return sorted(complete, key=lambda name: (preferred.index(name) if name in preferred else len(preferred), name))


def load_demo_data(root: Path = ROOT, answers_name: str | None = None) -> tuple[dict, list[dict]]:
    """Join saved answers to the benchmark by ID, never by list position.

    Bad/missing files produce an actionable UI message, not an uncaught exception.
    """
    benchmark = json.loads((root / "evaluation/benchmark.json").read_text(encoding="utf-8"))
    runs = available_evaluation_runs(root)
    answers_name = answers_name or (runs[0] if runs else None)
    if answers_name not in runs:
        raise FileNotFoundError("Select an available evaluation answer run.")
    report = json.loads((root / "evaluation/results" / answers_name).read_text(encoding="utf-8"))
    papers = benchmark["papers"]
    if not isinstance(papers, dict) or not isinstance(report["answers"], list):
        raise ValueError("Malformed benchmark or saved answers.")
    answers = {row["id"]: row for row in report["answers"]}
    records = []
    for query in benchmark["queries"]:
        saved = answers.get(query["id"], {})
        answer = saved.get("answer", ABSTENTION)
        passages = saved.get("passages", [])
        if not isinstance(answer, str) or not isinstance(passages, list):
            raise ValueError(f"Malformed saved answer for {query['id']}.")
        records.append({**saved, **query, "answer": answer, "passages": passages,
                        "saved_answer_available": bool(saved)})
    return papers, records


def demo_chunks(record: dict, papers: dict, metadata: dict | None = None) -> list[RetrievedChunk]:
    """Rehydrate saved passages; unavailable metadata and scores stay explicit."""
    metadata = metadata or {}
    chunks = []
    for number, passage in enumerate(record["passages"], 1):
        paper_id = passage["paper_id"]
        meta = metadata.get(paper_id, {})
        chunks.append(RetrievedChunk(
            rank=number, score=float("nan"), text=passage["text"], paper_id=paper_id,
            title=papers.get(paper_id, paper_id), section=passage.get("section", ""),
            source_url=f"https://arxiv.org/abs/{paper_id}", chunk_id=passage.get("chunk_id", ""),
            authors=meta.get("authors", []), published=(meta.get("published") or "")[:10],
            collection_areas=meta.get("collection_areas", []),
        ))
    return chunks


def load_live_retriever(root: Path = ROOT) -> ResearchRetriever:
    """Use the evaluated five-paper index, building it once if it is missing."""
    root = root.resolve()
    if root != ROOT:
        raise FileNotFoundError("Live mode expects this repository root.")
    from evaluation.run_retrieval import notebook_parser, run

    _, parser_source = notebook_parser()
    digest = hashlib.sha256(parser_source.encode())
    digest.update((root / "notebooks/ingest.py").read_bytes())
    for path in sorted((root / "data").glob("*.pdf")):
        digest.update(path.read_bytes())
    directory = root / ".evaluation_cache" / digest.hexdigest()[:12]
    if not (directory / "chroma.sqlite3").is_file():
        run(root / "evaluation/benchmark.json", root / ".evaluation_cache/live_retrieval.json",
            5, 60, 4, "cross-encoder/ms-marco-MiniLM-L6-v2", 8, True)
    import chromadb
    from langchain_huggingface import HuggingFaceEmbeddings

    collection = chromadb.PersistentClient(path=str(directory)).get_collection("evaluation_mpnet_cosine")
    if not collection.count():
        raise ValueError("The citable Chroma collection is empty.")
    embeddings = HuggingFaceEmbeddings(
        model_name="sentence-transformers/all-mpnet-base-v2",
        model_kwargs={"local_files_only": True}, encode_kwargs={"normalize_embeddings": True},
    )
    retriever = ResearchRetriever.from_persisted(
        embeddings, persist_directory=directory, collection_name="evaluation_mpnet_cosine",
        max_chunks_per_paper=4, rerank_model="cross-encoder/ms-marco-MiniLM-L6-v2",
        max_rerank_gap=8, order_by_vector=True,
    )
    return retriever


@lru_cache(maxsize=1)
def load_arxiv_retriever():
    """Search arXiv on demand instead of using the five-paper evaluation index."""
    from arxiv_search import ArxivRetriever

    return ArxivRetriever(ROOT / ".evaluation_cache" / "arxiv")


def arxiv_source_overview(chunks: list[RetrievedChunk], question: str) -> str:
    """Give a readable, cited fallback when retrieved passages cannot support an answer."""
    first_by_paper = list(dict((chunk.paper_id, chunk) for chunk in reversed(chunks)).values())
    first_by_paper.sort(key=lambda chunk: chunk.rank)
    selected = first_by_paper[:3]
    if not selected:
        return ABSTENTION
    papers = ", ".join(f"{chunk.title} [{chunk.rank}]" for chunk in selected)
    body = (f"I found papers that may help: {papers}. "
            "The retrieved passages do not establish a more specific answer yet; "
            "open the cited sources to check their findings.")
    return attach_evidence(body, chunks, question)


def arxiv_answer_prompt(question: str, context: str) -> str:
    """Ask for a short explanation, including partial findings when evidence is limited."""
    return f"""Explain the research to a reader who is new to this topic. Use only the numbered passages below.
Answer the question in 2 to 4 short, natural sentences. Explain what the papers found in your own words.
Put a passage citation like [1] after every factual claim. Keep numbers and comparisons exactly as reported.
If the passages support only part of the answer, explain that part and say what remains unverified.
Do not say no papers were found when passages are provided. Do not invent a result, a business outcome, or a citation.
Do not include a bibliography or an Evidence section.

Question: {question}

Passages:
{context}
"""


def live_answer(
    retriever: ResearchRetriever, question: str, persona_context: str,
    k: int = 5, min_papers: int | None = None, collection_area: str | None = None,
    rewrite: bool = False, model: str = MODEL, arxiv_style: bool = False,
) -> tuple[str, list[RetrievedChunk]]:
    """Retrieve with synthesis reservations, generate via the chosen model, and attach quotes."""
    if model not in MODELS:
        raise ValueError("Select a supported live model.")
    query = reformat_prompt(question) if rewrite else question
    chunks = retriever.retrieve(
        query, k=k, fetch_k=60, collection_area=collection_area,
        min_papers=min_papers if min_papers is not None else recommend_min_papers(question),
    )
    if not chunks:
        return ABSTENTION, []
    if asks_which_papers(question):
        return (arxiv_source_overview(chunks, question) if arxiv_style
                else paper_search_answer(chunks, question)), chunks
    from evaluation.run_answers import notebook_prompt

    context = (retriever.format_focused_context(question, chunks)
               if needs_focused_context(question) else retriever.format_context(chunks))
    prompt = (arxiv_answer_prompt(question, context) if arxiv_style else
              notebook_prompt().format(question=question, context=context))
    if model.startswith("gemini-"):
        # Match the notebook's optional provider; no cloud dependency in offline mode.
        from dotenv import load_dotenv
        from google import genai

        load_dotenv(ROOT / ".env", override=False)
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("Set GEMINI_API_KEY to use the selected Gemini model.")
        with genai.Client(api_key=api_key, http_options={"timeout": 45_000}) as client:
            response = client.models.generate_content(model=model, contents=prompt, config={"temperature": 0})
            answer = response.text
    else:
        payload = json.dumps({
            "model": model, "prompt": prompt, "stream": False,
            "options": {"temperature": 0, "seed": 42,
                        "num_ctx": 4096 if arxiv_style else 8192,
                        "num_predict": 280 if arxiv_style else 550},
            **({"keep_alive": "30m"} if arxiv_style else {}),
        }).encode("utf-8")
        request = Request(OLLAMA_HOST + "/api/generate", data=payload,
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=180) as response:
            answer = json.loads(response.read())["response"]
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("The model returned no answer.")
    if arxiv_style and (NONANSWER.search(answer) or answer.strip() == ABSTENTION):
        return arxiv_source_overview(chunks, question), chunks
    checked = attach_evidence(answer, chunks, question)
    if answer_issues(checked, chunks):
        matches = (arxiv_source_overview(chunks, question) if arxiv_style
                   else paper_search_answer(chunks, question))
        return (("I could not verify a cited answer. Here are source matches to inspect:\n\n" + matches)
                if matches != ABSTENTION else ABSTENTION), chunks
    return checked, chunks


def try_live_answer(retriever: ResearchRetriever, question: str, persona_context: str, **kwargs) -> tuple[tuple | None, str | None]:
    """Contain service failures at the presentation boundary so saved demo stays usable."""
    try:
        return live_answer(retriever, question, persona_context, **kwargs), None
    except Exception as error:
        return None, f"Live mode unavailable ({type(error).__name__}); browsing saved benchmark answers."


def safe_arxiv_url(url: str) -> str | None:
    """Only expose direct arXiv links from provenance metadata."""
    parsed = urlparse(url)
    return url if parsed.scheme in {"https", "http"} and parsed.netloc == "arxiv.org" else None


def render_answer(st, question: str, answer: str, chunks: list[RetrievedChunk], persona_context: str, persona_name: str = "KPMG Consultant") -> None:
    """Present business hypotheses, mechanical checks, and original passages separately."""
    insight = format_structured_business_insight(question, answer, chunks, persona_context)
    business, technical, sources = st.tabs([
        "KPMG Business Insight Translation", "Grounded Technical Answer & Mechanical Verification",
        "Retrieved Source Passages & Provenance",
    ])
    with business:
        confidence = insight.confidence
        st.metric("Evidence review tier", confidence.tier)
        st.metric("Heuristic evidence score", f"{confidence.overall_score:.0%}")
        st.caption(confidence.rationale)
        for column, label, value in zip(st.columns(4),
                ("Retrieval signal", "Citation coverage", "Quote/numeric verification", "Source diversity"),
                (confidence.retrieval_signal, confidence.citation_coverage,
                 confidence.quote_verification, confidence.source_diversity)):
            column.metric(label, f"{value:.0%}")
        if insight.validation_warnings:
            st.warning("Business action withheld: " + "; ".join(insight.validation_warnings))
        st.download_button("Download executive brief", export_executive_brief_markdown(insight, persona_name),
                           file_name="kpmg-executive-brief.md", mime="text/markdown")
        st.caption("Business framing is a proposed application for review, not a paper finding.")
        for title, body in (("What the Study Found", insight.what_study_found),
                            ("Why It Matters to KPMG", insight.why_it_matters_to_kpmg),
                            ("What KPMG Could Consider · Proportionate Guardrails", insight.what_kpmg_could_consider)):
            st.subheader(title)
            st.write(body)
    with technical:
        st.write(answer)
        issues = answer_issues(answer, chunks)
        if issues:
            for issue in issues:
                st.warning(issue)
        else:
            st.success("Mechanical checks passed (or clean abstention).")
        st.info("Citation and verbatim-quote checks do not establish semantic correctness. Human review required.")
        st.code(insight.sources_block or "No retrieved sources.", language=None)
    with sources:
        for chunk in chunks:
            with st.expander(f"[{chunk.rank}] {chunk.title} · {chunk.section}"):
                st.write({"Paper ID": chunk.paper_id, "Chunk ID": chunk.chunk_id,
                          "Cosine/rerank score": chunk.score if math.isfinite(chunk.score) else "Not saved",
                          "Authors": chunk.authors or "Not saved", "Date": chunk.published or "Not saved",
                          "Collection areas": chunk.collection_areas or "Not saved"})
                st.caption("Live scores are cross-encoder scores, not cosine probabilities.")
                url = safe_arxiv_url(chunk.source_url)
                if url:
                    st.link_button("Open arXiv paper", url)
                st.text(chunk.text)


def main() -> None:
    """Start a resilient review UI; model imports occur only on live-mode selection."""
    import streamlit as st

    st.set_page_config(page_title="KPMG Research Insights", layout="wide")
    st.title("KPMG Research Insights")
    personas = selectable_personas()
    key = st.sidebar.selectbox("KPMG Stakeholder Persona", list(personas),
                               format_func=lambda key: personas[key].name)
    persona = personas[key]
    st.sidebar.write(persona.context)
    mode = st.sidebar.radio("Execution mode", ["Offline benchmark demo", "Live RAG"])
    model = st.sidebar.selectbox("Live LLM model", MODELS)
    if model.startswith("gemini-"):
        st.sidebar.caption("Gemini sends the question and retrieved public passages to Google. "
                           "Install notebooks/requirements-gemini.txt; requires credentials and model availability.")
    area = st.sidebar.selectbox("KPMG Business Area Filter", ["Auto", "All"] + list(KPMG_COLLECTION_AREAS))
    k = st.sidebar.slider("Top-k chunks", 3, 10, 5)
    synthesis = st.sidebar.selectbox("Cross-paper synthesis (minimum papers)", ["Auto", "1", "2", "3"])
    rewrite = st.sidebar.checkbox("Rewrite business queries for retrieval", value=False)
    retriever = None
    if mode == "Live RAG":
        try:
            retriever = st.cache_resource(load_live_retriever)()
        except Exception as error:
            st.warning(f"Live mode unavailable ({type(error).__name__}); using saved benchmark demo.")
    if retriever is not None:
        question = st.text_input("Ask a research question")
        if st.button("Generate insight"):
            if not question.strip():
                st.warning("Enter a research question.")
            else:
                selected_area = infer_collection_area(question) if area == "Auto" else None if area == "All" else area
                with st.spinner("Retrieving and checking evidence..."):
                    result, error = try_live_answer(
                        retriever, question, persona.context, k=k,
                        min_papers=None if synthesis == "Auto" else int(synthesis),
                        collection_area=selected_area, rewrite=rewrite, model=model,
                    )
                if error:
                    st.warning(error)
                    retriever = None
                else:
                    st.session_state["live_result"] = (question, *result)
        if retriever is not None:
            if "live_result" in st.session_state:
                question, answer, chunks = st.session_state["live_result"]
                render_answer(st, question, answer, chunks, persona.context, persona.name)
            return
    st.info("Saved benchmark demo: 25 fixed questions. Retrieval controls apply only in live mode; "
            "saved answers and passage order are unchanged. These are diagnostic outputs, not validated business advice.")
    try:
        runs = available_evaluation_runs()
        if not runs:
            st.warning("No saved evaluation answer runs are available.")
            return
        run = st.selectbox("Saved evaluation run", runs)
        papers, records = load_demo_data(answers_name=run)
        metadata = load_paper_metadata(ROOT / "arxiv_data/metadata/papers.jsonl")
        if not records:
            st.warning("No saved benchmark questions are available.")
            return
        record = st.selectbox("Benchmark question", records, format_func=lambda row: f"{row['id']}: {row['query']}")
        if not record["saved_answer_available"]:
            st.warning("No saved answer for this question.")
        render_answer(st, record["query"], record["answer"], demo_chunks(record, papers, metadata), persona.context, persona.name)
        st.subheader("Five sample paper insights")
        for paper_id, title in papers.items():
            sample = next((row for row in records if row["relevant_papers"] == [paper_id]), None)
            with st.expander(title):
                if sample:
                    insight = format_structured_business_insight(
                        sample["query"], sample["answer"], demo_chunks(sample, papers, metadata), persona.context
                    )
                    st.write(insight.what_study_found)
                    st.write(insight.why_it_matters_to_kpmg)
                    st.write(insight.what_kpmg_could_consider)
                    for warning in insight.validation_warnings:
                        st.warning(warning)
    except (OSError, ValueError, KeyError, TypeError) as error:
        st.error(f"Saved demo files are missing or malformed ({type(error).__name__}). "
                 "Restore evaluation/benchmark.json and the saved answer runs from the repository.")


if __name__ == "__main__":
    main()
