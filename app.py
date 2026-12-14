"""Streamlit research review UI with a model-free saved-benchmark fallback.

Run from the repository root: streamlit run app.py
Importing helpers neither imports Streamlit nor initializes models or services.
"""

import json
import hashlib
import math
import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "notebooks"))

from answer_validation import ABSTENTION, NONANSWER, PAPER_SEARCH_STOPWORDS, WORDS, answer_issues, attach_evidence, paper_search_answer, search_word
import confidence as confidence_scoring
from business_translator import (
    KPMG_COLLECTION_AREAS, format_structured_business_insight, model_confidence_markdown,
    export_executive_brief_markdown, infer_collection_area, recommend_min_papers, reformat_prompt,
)
from personas import selectable_personas
from retrieval import (
    ResearchRetriever, RetrievedChunk, asks_which_papers, load_paper_metadata,
    needs_focused_context,
)

OLLAMA_HOST = "http://127.0.0.1:11434"
MODEL = "qwen2.5:7b"
MODELS = ("llama3.2", "qwen2.5:7b", "gemini-1.5-flash")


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
    preferred = ("answers_confidence_qwen.json", "answers_after_parser_integrated.json",
                 "answers_confidence_llama32.json", "answers_qwen_branch_final.json",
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


GENERATION_OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 550}


def ollama_generate(prompt: str, model: str, options: dict, *, top_logprobs: int = 5,
                    timeout: int = 180, schema: dict | None = None) -> dict:
    """Call local Ollama and request token log-probabilities for confidence scoring.

    With `schema`, Ollama constrains the output to that JSON schema and keeps the
    model loaded between live requests.
    """
    payload = json.dumps({
        "model": model, "prompt": prompt, "stream": False, "options": options,
        "logprobs": top_logprobs > 0, "top_logprobs": top_logprobs,
        **({"keep_alive": "30m", "format": schema} if schema is not None else {}),
    }).encode("utf-8")
    request = Request(OLLAMA_HOST + "/api/generate", data=payload,
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def arxiv_source_overview(chunks: list[RetrievedChunk], question: str) -> str:
    """Give a readable, cited fallback when retrieved passages cannot support an answer."""
    first_by_paper = list(dict((chunk.paper_id, chunk) for chunk in reversed(chunks)).values())
    first_by_paper.sort(key=lambda chunk: chunk.rank)
    selected = first_by_paper[:3]
    if not selected:
        return ABSTENTION
    papers = ", ".join(f"{chunk.title} [{chunk.rank}]" for chunk in selected)
    refs = " ".join(f"[{chunk.rank}]" for chunk in selected)
    bullets = "\n".join(f"- {chunk.title} [{chunk.rank}]" for chunk in selected)
    body = (f"I found papers that may help with your question: {papers}.\n\n"
            f"The retrieved passages show what these papers cover, but they do not establish a more specific answer yet {refs}.\n\n"
            f"Read the cited passages before drawing a conclusion from these possible matches {refs}.\n\n"
            f"{bullets}")
    return attach_evidence(body, chunks, question)


def arxiv_context_chunks(question: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """Keep passages containing the question's distinguishing terms in the model prompt."""
    if len(chunks) <= 3:
        return chunks
    terms = {search_word(word) for word in WORDS.findall(question.lower())
             if len(word) > 3 and word not in PAPER_SEARCH_STOPWORDS}
    focus = terms - {"answer", "retrieval", "augmented", "generation", "rag", "llm",
                     "model", "research", "study", "system"}
    if focus:
        terms = focus
    appearances = [set(map(search_word, WORDS.findall(chunk.text.lower()))) for chunk in chunks]
    top_paper = chunks[0].paper_id
    top_matches = [index for index, chunk in enumerate(chunks)
                   if chunk.paper_id == top_paper and terms & appearances[index]]
    other_matches = [index for index, chunk in enumerate(chunks)
                     if chunk.paper_id != top_paper and terms & appearances[index]]
    if (len(top_matches) >= 2 and top_matches[0] == 0
            and (not other_matches or chunks[0].score - max(chunks[index].score for index in other_matches) >= .12)):
        return [chunks[index] for index in top_matches[:3]]
    ranked = sorted(range(len(chunks)), key=lambda index: (
        -len(terms & appearances[index]), index))
    chosen = set(ranked[:3])
    return [chunk for index, chunk in enumerate(chunks) if index in chosen]


def arxiv_answer_prompt(question: str, context: str) -> str:
    """Ask for source-grounded sentences; code assembles the requested layout."""
    return f"""Explain the research in plain English, using only the numbered passages below.
Return a JSON object with exactly three paragraphs and 2 or 3 bullets. Each paragraph contains
exactly two complete sentences, each roughly 15 to 35 words. Paragraph 1 directly answers the
question; paragraph 2 explains the method or human review used to test it; paragraph 3 reports
a directly related numerical finding or another procedure stated in the cited passages.
Save numerical findings for paragraph 3 when possible. Stay on the exact property in the
question: do not fill space with adjacent metrics just because the passage mentions them.
Do not discuss limitations, future performance, guarantees, or the quality of the evidence.
Bullets give the key takeaways. For each sentence and bullet, put the
claim in "text" and one supporting passage number in "citation". Do not put [n] in the text;
the application adds the citation at the end. Every claim must be supported by its cited passage.
Each paragraph must add a new point; do not repeat a claim in another paragraph.
Keep numbers and comparisons exactly as reported. If evidence supports only part of the answer,
explain that part and identify what remains unverified. Do not invent results or business advice.
Preserve qualifiers in the source, such as "-like", "estimated", or "preliminary".
Do not infer outcomes or quality from a method description. An evaluation method
measures or estimates a property; it does not ensure the property holds in future answers.
Keep human reviewer agreement separate from the system's score; one does not calculate the other
unless the cited passage explicitly says so.
Avoid words such as "ensures", "guarantees", "proves", "fully automated", "comprehensive", and
"subjective" unless the cited passage explicitly supports that exact claim.
Use only passages that directly address the question, even if other retrieved papers are related.
Do not merely list paper titles when the passages describe a method or finding.

Question: {question}

Passages:
{context}
"""


def arxiv_answer_schema(chunks: list[RetrievedChunk]) -> dict:
    sentence = {"type": "object", "properties": {
        "text": {"type": "string"},
        "citation": {"type": "integer", "enum": [chunk.rank for chunk in chunks]},
    }, "required": ["text", "citation"], "additionalProperties": False}
    return {"type": "object", "properties": {
        "paragraphs": {"type": "array", "minItems": 3, "maxItems": 3, "items": {
            "type": "object", "properties": {
                "sentences": {"type": "array", "minItems": 2, "maxItems": 2, "items": sentence},
            }, "required": ["sentences"], "additionalProperties": False,
        }},
        "bullets": {"type": "array", "minItems": 2, "maxItems": 3, "items": sentence},
    }, "required": ["paragraphs", "bullets"], "additionalProperties": False}


ARXIV_OVERCLAIM = re.compile(
    r"\b(?:ensur(?:e|es|ed)|guarantee(?:s|d)?|prov(?:e|es|ed)|perfect(?:ly)?|always|"
    r"without human intervention|future answers|all possible scenarios|limited by|"
    r"may still|comprehensiveness|fully automated|not provided|not reported|"
    r"not specified|no details|unclear)\b", re.I,
)


def arxiv_source_sentence(chunk: RetrievedChunk, question: str, claim: str, used: set[str]) -> str:
    """Quote a complete passage sentence when generated prose makes an overclaim."""
    candidates = re.split(r"(?<=[.!?])\s+(?=[A-Z])", " ".join(chunk.text.split()))
    terms = {word for word in WORDS.findall((question + " " + claim).lower())
             if len(word) > 3 and word not in PAPER_SEARCH_STOPWORDS}
    candidates = [candidate for candidate in candidates
                  if 9 <= len(candidate.split()) <= 40
                  and candidate[0].isupper()
                  and candidate.endswith((".", "!", "?"))
                  and not re.search(r"https?://|\[[^]]+\]|\b(?:question|answer|statement|prompt):", candidate, re.I)
                  and not re.match(r"(?:Given|Consider|Provide|Create|Do not)\b", candidate, re.I)]
    if not candidates:
        return " ".join(chunk.text.split())[:240].rsplit(" ", 1)[0]
    return max(candidates, key=lambda candidate: (
        candidate not in used,
        not re.search(r"\b\w+-\s+\w+\b|\w+\([^)]*\)|\b(?:API\d+|https?://)", candidate),
        len(terms & set(WORDS.findall(candidate.lower()))),
        -abs(len(candidate.split()) - 22),
    ))


def arxiv_claim_needs_quote(claim: str, source: str) -> bool:
    """Flag clear overclaims and evaluative terms absent from the cited passage."""
    if ARXIV_OVERCLAIM.search(claim):
        return True
    if re.search(r"\bscore\b", claim, re.I):
        score_mentions = list(re.finditer(r"\bscore\b", source, re.I))
        if not score_mentions or all(match.start() > len(source) - 100 for match in score_mentions):
            return True
    if (re.search(r"\bannotators?\b.*\bagree\w*\s+with\b", claim, re.I)
            and re.search(r"\b(?:two|2) annotators? agreed\b", source, re.I)):
        return True
    if (re.search(r"\bscore\b.*\b(?:annotators?|reviewers?)\b|\b(?:annotators?|reviewers?)\b.*\bscore\b", claim, re.I)
            and not re.search(r"\bscore\b.{0,100}\b(?:annotators?|reviewers?)\b|\b(?:annotators?|reviewers?)\b.{0,100}\bscore\b", source, re.I)):
        return True
    evaluative = {"accuracy", "effectiveness", "reliability"}
    return any(re.search(rf"\b{term}\b", claim, re.I)
               and not re.search(rf"\b{term}\b", source, re.I)
               for term in evaluative)


def render_arxiv_answer(raw: str, chunks: list[RetrievedChunk], question: str = "") -> str:
    """Put citations at sentence ends and replace unsupported certainty with source text."""
    structured = json.loads(raw)
    if not isinstance(structured, dict):
        raise ValueError("The model did not return a structured summary.")
    paragraphs, bullets = structured.get("paragraphs"), structured.get("bullets")
    if not isinstance(paragraphs, list) or len(paragraphs) != 3 or not isinstance(bullets, list) or not 2 <= len(bullets) <= 3:
        raise ValueError("The model omitted a paragraph or takeaway.")
    allowed = {chunk.rank for chunk in chunks}
    by_rank = {chunk.rank: chunk for chunk in chunks}
    used_quotes: set[str] = set()
    seen_prose: set[str] = set()

    def cited(item, prose=False, allow_quote=True):
        if not isinstance(item, dict) or type(item.get("citation")) is not int or item["citation"] not in allowed:
            raise ValueError("The model cited an unknown passage.")
        value = item.get("text")
        if not isinstance(value, str) or re.search(r"\[\d+\]", value):
            raise ValueError("The model returned malformed sentence text.")
        value = " ".join(value.split())
        if not value or len(re.split(r"(?<=[.!?])\s+(?=[A-Z])", value)) != 1:
            raise ValueError("Each summary item must contain one sentence.")
        normalized = re.sub(r"\W+", " ", value.lower()).strip()
        repeated = prose and normalized in seen_prose
        if prose:
            seen_prose.add(normalized)
        chunk = by_rank[item["citation"]]
        if repeated or arxiv_claim_needs_quote(value, chunk.text):
            if not allow_quote:
                return None
            quote = arxiv_source_sentence(chunk, question, value, used_quotes)
            used_quotes.add(quote)
            quote = re.sub(r"^[A-Z][a-z]+(?: [a-z]+)? (?=(?:To|We|For)\b)", "", quote)
            value = f"The cited passage states: “{quote.rstrip('.!?')}”"
        ending = value[-1] if value[-1] in ".!?" else "."
        if value[-1] in ".!?":
            value = value[:-1].rstrip()
        return f"{value} [{item['citation']}]{ending}"

    prose = []
    for paragraph in paragraphs:
        sentences = paragraph.get("sentences") if isinstance(paragraph, dict) else None
        if not isinstance(sentences, list) or len(sentences) != 2:
            raise ValueError("Each paragraph must have two sentences.")
        rendered = []
        quote_used = False
        for sentence in sentences:
            line = cited(sentence, prose=True, allow_quote=not quote_used)
            if line:
                rendered.append(line)
                quote_used |= "The cited passage states:" in line
        prose.append(" ".join(rendered))
    takeaway_lines = [cited(bullet, allow_quote=False) for bullet in bullets]
    takeaway_lines = [line for line in takeaway_lines if line]
    if len(takeaway_lines) < 2:
        takeaway_lines.extend(cited(bullet) for bullet in bullets
                              if arxiv_claim_needs_quote(bullet["text"], by_rank[bullet["citation"]].text))
    return "\n\n".join(prose) + "\n\n" + "\n".join(f"- {line}" for line in takeaway_lines[:3])


def arxiv_answer_format_ok(answer: str) -> bool:
    """Require three cited paragraphs and cited bullets before showing a live summary."""
    body = re.split(r"\n\s*Evidence\s*:", answer, maxsplit=1, flags=re.I)[0].strip()
    blocks = [block.strip() for block in re.split(r"\n\s*\n", body) if block.strip()]
    paragraphs = [block for block in blocks if not block.startswith("- ")]
    bullets = [line.strip() for line in body.splitlines() if line.strip().startswith("- ")]
    if len(paragraphs) != 3 or len(bullets) < 2:
        return False
    cited_end = re.compile(r"\[\d+\]\s*[.!?]?$", re.I)
    for paragraph in paragraphs:
        sentences = re.split(r"(?<=[.!?])\s+(?!\[\d+\])", paragraph)
        if not all(cited_end.search(sentence.strip()) for sentence in sentences if re.search(r"[A-Za-z]", sentence)):
            return False
    return all(cited_end.search(bullet) for bullet in bullets)


def live_answer(
    retriever: ResearchRetriever, question: str, persona_context: str,
    k: int = 5, min_papers: int | None = None, collection_area: str | None = None,
    rewrite: bool = False, model: str = MODEL, arxiv_style: bool = False,
    trace: dict | None = None,
) -> tuple[str, list[RetrievedChunk]]:
    """Retrieve with synthesis reservations, generate via the chosen model, and attach quotes.

    When `trace` is a dict it receives what confidence scoring needs: the prompt,
    the passage context, the raw draft and its token log-probabilities.
    """
    if model not in MODELS:
        raise ValueError("Select a supported live model.")
    trace = trace if trace is not None else {}
    trace.update(model=model, kind="abstention", draft=None, logprobs=None, prompt=None, context=None)
    query = reformat_prompt(question) if rewrite else question
    chunks = retriever.retrieve(
        query, k=k, fetch_k=30 if arxiv_style else 60, collection_area=collection_area,
        min_papers=min_papers if min_papers is not None else recommend_min_papers(question),
    )
    if not chunks:
        return ABSTENTION, []
    if asks_which_papers(question):
        trace["kind"] = "paper_matches"
        return (arxiv_source_overview(chunks, question) if arxiv_style
                else paper_search_answer(chunks, question)), chunks
    from evaluation.run_answers import notebook_prompt

    context_chunks = arxiv_context_chunks(question, chunks) if arxiv_style else chunks
    context = (retriever.format_focused_context(question, context_chunks)
               if needs_focused_context(question) else retriever.format_context(context_chunks))
    prompt = (arxiv_answer_prompt(question, context) if arxiv_style else
              notebook_prompt().format(question=question, context=context))
    schema = arxiv_answer_schema(chunks) if arxiv_style else None
    options = ({**GENERATION_OPTIONS, "num_ctx": 4096, "num_predict": 650}
               if arxiv_style else GENERATION_OPTIONS)
    trace.update(prompt=prompt, context=context, schema=schema, options=options)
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
        generated = ollama_generate(prompt, model, options, **({"schema": schema} if schema is not None else {}))
        answer = generated["response"]
        trace["logprobs"] = generated.get("logprobs")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("The model returned no answer.")
    if arxiv_style:
        try:
            answer = render_arxiv_answer(answer, chunks, question)
        except (ValueError, TypeError, KeyError):
            trace["kind"] = "paper_matches"
            return arxiv_source_overview(chunks, question), chunks
        if NONANSWER.search(answer):
            trace["kind"] = "paper_matches"
            return arxiv_source_overview(chunks, question), chunks
    trace.update(draft=answer, kind="answer")
    checked = attach_evidence(answer, chunks, question)
    if arxiv_style and (answer_issues(checked, chunks) or not arxiv_answer_format_ok(checked)):
        trace["kind"] = "source_review"
        trace["unverified_answer"] = checked
        return arxiv_source_overview(chunks, question), chunks
    if answer_issues(checked, chunks):
        trace["kind"] = "source_review"
        trace["unverified_answer"] = checked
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


def assess_live_confidence(
    question: str, answer: str, chunks: list[RetrievedChunk], trace: dict | None,
    consistency_samples: int = 0,
) -> confidence_scoring.ConfidenceReport:
    """Measure confidence for a live answer; extra model calls degrade gracefully.

    Retrieval: cross-encoder relevance of each passage to the original question.
    Generation: token log-probabilities captured during answering.
    Self-check: P(Yes) when the same local model audits the answer (one short call).
    Consistency (optional): agreement with `consistency_samples` sampled answers.
    """
    trace = trace or {}
    model = trace.get("model") or MODEL
    not_measured = {}
    logits = confidence_scoring.cross_encoder_logits(question, chunks)
    if logits is None:
        not_measured["retrieval"] = "Relevance model unavailable offline."
    kind = trace.get("kind")
    abstained = kind == "answer" and bool(re.search(
        r"\b(?:provided\s+)?(?:papers?|passages?)\s+(?:do|does)\s+not\s+(?:directly\s+)?(?:address|answer|provide)\b",
        answer, re.I)) and not re.search(r"\[\d+\]", answer)
    llm_answer = kind in {"answer", "source_review"} and not abstained
    self_check = None
    samples = []
    if not llm_answer:
        reason = "No generated answer to score (search results or abstention)."
        not_measured.update(citation_choice=reason, wording=reason, self_check=reason, consistency=reason)
    elif model.startswith("gemini-"):
        reason = "Not available for Gemini (no token probabilities)."
        not_measured.update(citation_choice=reason, wording=reason, self_check=reason,
                            consistency="Only available for local models.")
    else:
        if not trace.get("logprobs"):
            not_measured.update(citation_choice="The model did not return token probabilities.",
                                wording="The model did not return token probabilities.")
        audited = trace.get("unverified_answer") or answer
        try:
            response = ollama_generate(
                confidence_scoring.self_check_prompt(question, trace.get("context") or "", audited),
                model, {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 24},
                top_logprobs=10, timeout=120)
            self_check = confidence_scoring.parse_self_check(response)
        except Exception:
            not_measured["self_check"] = "The self-check call to the local model failed."
        if consistency_samples > 0 and trace.get("prompt"):
            for seed in range(1, consistency_samples + 1):
                try:
                    response = ollama_generate(
                        trace["prompt"], model,
                        {**(trace.get("options") or GENERATION_OPTIONS), "temperature": 0.8, "seed": seed},
                        top_logprobs=0,
                        **({"schema": trace["schema"]} if trace.get("schema") is not None else {}))
                    sample = response.get("response", "")
                    if trace.get("schema") is not None:
                        try:
                            sample = render_arxiv_answer(sample, chunks, question)
                        except (ValueError, TypeError, KeyError):
                            continue
                    samples.append(sample)
                except Exception:
                    break
            if not samples:
                not_measured["consistency"] = "Sampling extra answers failed."
        else:
            not_measured["consistency"] = "Off. Turn on the consistency check to sample extra answers."
    # Token signals describe the model's draft. If a source-review fallback replaced it,
    # the report is capped Low; relevance is still measured for the passages it cited.
    generation = confidence_scoring.generation_signals(trace.get("logprobs")) if llm_answer else None
    body = re.split(r"\n\s*Evidence\s*:", trace.get("unverified_answer") or answer, maxsplit=1, flags=re.I)[0]
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", body)}
    return confidence_scoring.build_report(
        question, answer, chunks,
        retrieval=confidence_scoring.retrieval_signals(chunks, logits, cited),
        generation=generation, self_check=self_check,
        consistency=confidence_scoring.consistency_signals(trace.get("draft") or answer, samples) if samples else None,
        not_measured=not_measured,
    )


def saved_confidence(record: dict, chunks: list[RetrievedChunk], run: str | None,
                     root: Path = ROOT) -> confidence_scoring.ConfidenceReport:
    """Confidence for a saved benchmark answer without loading any model.

    Uses signals stored with the run (new runs) or a precomputed relevance file
    (evaluation/results/confidence/<run>); anything else is reported as not recorded.
    """
    stored = record.get("confidence_signals") or {}
    sidecar = {}
    if run:
        try:
            path = root / "evaluation/results/confidence" / run
            sidecar = json.loads(path.read_text(encoding="utf-8"))["questions"].get(record["id"], {})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            sidecar = {}
    logits = stored.get("retrieval_logits") or sidecar.get("retrieval_logits")
    answer = record["answer"]
    reason = "Not recorded for this saved run."
    not_measured = {"consistency": "Only measured for live questions."}
    if logits is None:
        not_measured["retrieval"] = "Relevance scores were not saved for this run."
    generation = confidence_scoring.generation_signals(
        confidence_scoring.expand_logprobs(stored.get("logprobs")))
    check = stored.get("self_check_response")
    self_check = confidence_scoring.parse_self_check(
        {"response": check.get("response", ""),
         "logprobs": confidence_scoring.expand_logprobs(check.get("logprobs"))}
    ) if isinstance(check, dict) else None
    if generation is None:
        not_measured.update(citation_choice=reason, wording=reason)
    if self_check is None:
        not_measured["self_check"] = reason
    unverified = stored.get("draft_answer") if record.get("response_kind") == "source_review" else None
    body = re.split(r"\n\s*Evidence\s*:", unverified or answer, maxsplit=1, flags=re.I)[0]
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", body)}
    return confidence_scoring.build_report(
        record["query"], answer, chunks,
        retrieval=confidence_scoring.retrieval_signals(chunks, logits, cited),
        generation=generation, self_check=self_check, not_measured=not_measured,
    )


def safe_arxiv_url(url: str) -> str | None:
    """Only expose direct arXiv links from provenance metadata."""
    parsed = urlparse(url)
    return url if parsed.scheme in {"https", "http"} and parsed.netloc == "arxiv.org" else None


def render_confidence(st, report) -> None:
    """Tier callout plus the signals behind it; Low/No answer tells reviewers what to do next."""
    data = report.to_dict()
    headline = (f"{data['tier']} confidence ({data['percent']}%)" if data["percent"] is not None
                else data["tier"])
    message = f"**{headline}.** {data['action']}"
    {"High": st.success, "Medium": st.warning}.get(data["tier"], st.error)(message)
    with st.expander("How confident is the model? Signals behind this score"):
        st.caption(data["summary"])
        for component in data["components"]:
            if component["value"] is None:
                st.caption(f"{component['label']}: {component['note']}")
            else:
                suffix = " (in score)" if component.get("in_score") else ""
                st.progress(component["value"], text=f"{component['label']}{suffix}: {component['value']:.0%}")
        for cap in data["caps"]:
            st.caption(f"Limit applied: {cap}")
        if data["uncertain_spans"]:
            st.caption("Words the model was least sure about: " + ", ".join(
                f"\"{span['text']}\" ({span['probability']:.0%})" for span in data["uncertain_spans"][:6]))
        if data["self_reported"] is not None:
            st.caption(f"Model's stated confidence: {data['self_reported']:.0%} (self-reported, not used in the score).")
        st.caption(data["method"].get("note", ""))


def render_answer(st, question: str, answer: str, chunks: list[RetrievedChunk], persona_context: str,
                  persona_name: str = "KPMG Consultant", report=None) -> None:
    """Present business hypotheses, mechanical checks, and original passages separately."""
    if report is None:
        report = confidence_scoring.build_report(question, answer, chunks, not_measured={
            key: "Not measured in this view." for key in ("retrieval", "citation_choice", "wording",
                                                           "self_check", "consistency")})
    render_confidence(st, report)
    insight = format_structured_business_insight(question, answer, chunks, persona_context,
                                                 model_confidence=report)
    business, technical, sources = st.tabs([
        "KPMG Business Insight Translation", "Grounded Technical Answer & Mechanical Verification",
        "Retrieved Source Passages & Provenance",
    ])
    with business:
        confidence = insight.confidence
        st.metric("Model confidence", f"{report.percent}%" if report.percent is not None else "—", report.tier,
                  delta_color="off")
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
        st.download_button("Download executive brief", export_executive_brief_markdown(insight, persona_name, report),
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
    consistency = st.sidebar.checkbox("Consistency check (3 extra samples, slower)", value=False)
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
                trace = {}
                with st.spinner("Retrieving, answering and measuring confidence..."):
                    result, error = try_live_answer(
                        retriever, question, persona.context, k=k,
                        min_papers=None if synthesis == "Auto" else int(synthesis),
                        collection_area=selected_area, rewrite=rewrite, model=model, trace=trace,
                    )
                    report = None if error else assess_live_confidence(
                        question, *result, trace, consistency_samples=3 if consistency else 0)
                if error:
                    st.warning(error)
                    retriever = None
                else:
                    st.session_state["live_result"] = (question, *result, report)
        if retriever is not None:
            if "live_result" in st.session_state:
                question, answer, chunks, report = st.session_state["live_result"]
                render_answer(st, question, answer, chunks, persona.context, persona.name, report)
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
        record_chunks = demo_chunks(record, papers, metadata)
        render_answer(st, record["query"], record["answer"], record_chunks, persona.context, persona.name,
                      saved_confidence(record, record_chunks, run))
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
