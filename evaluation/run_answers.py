"""Generate fresh answers using the notebook's prompt and local Ollama model."""

import argparse
import ast
import hashlib
import json
import sys
import time
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "notebooks"))
from retrieval import (  # noqa: E402
    ResearchRetriever, RetrievedChunk, asks_which_papers, needs_focused_context,
    needs_multiple_papers,
)
from answer_validation import (  # noqa: E402
    ABSTENTION, answer_issues, attach_evidence, paper_search_answer,
)
import confidence as confidence_scoring  # noqa: E402

GENERATION_OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 550}


def notebook_prompt():
    notebook = json.loads((ROOT / "notebooks/eda_workbook.ipynb").read_text(encoding="utf-8"))
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        source = "".join(cell.get("source", []))
        if "PROMPT =" not in source:
            continue
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "PROMPT"
                for target in node.targets
            ):
                return ast.literal_eval(node.value)
    raise RuntimeError("Notebook PROMPT assignment not found")


def ask_ollama(prompt, model, host, options=None, top_logprobs=0):
    body = {"model": model, "prompt": prompt, "stream": False,
            "options": options or GENERATION_OPTIONS}
    if top_logprobs:
        body.update(logprobs=True, top_logprobs=top_logprobs)
    payload = json.dumps(body).encode()
    request = urllib.request.Request(
        f"{host.rstrip('/')}/api/generate", payload,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=600) as response:
        return json.load(response)


def json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def load_snapshot(retrieval, benchmark):
    """Read the exact passages and prompt context saved by run_retrieval.py."""
    if retrieval.get("snapshot_version") != 1:
        raise ValueError("Retrieval report has no frozen passages. Run run_retrieval.py "
                         "with a new --output path, then pass that file as --retrieval.")
    if retrieval.get("benchmark_sha256") != json_digest(benchmark):
        raise ValueError("Benchmark differs from the retrieval snapshot. Regenerate retrieval.")
    expected = {item["id"]: item["query"] for item in benchmark["queries"]}
    if len(expected) != len(benchmark["queries"]):
        raise ValueError("Benchmark contains duplicate query IDs.")
    snapshots = {}
    formatter = ResearchRetriever(None)
    for row in retrieval["queries"]:
        query_id = row["id"]
        if query_id in snapshots or query_id not in expected or row["query"] != expected[query_id]:
            raise ValueError(f"Snapshot query mismatch: {query_id}")
        chunks = [RetrievedChunk(**chunk) for chunk in row["retrieved_chunks"]]
        if [c.rank for c in chunks] != list(range(1, len(chunks) + 1)):
            raise ValueError(f"Snapshot passage ranks must be consecutive: {query_id}")
        if (row["context"] != formatter.format_context(chunks)
                or row["source_list"] != formatter.format_sources(chunks)):
            raise ValueError(f"Snapshot context or sources differ from passages: {query_id}")
        snapshots[query_id] = row
    if set(snapshots) != set(expected):
        raise ValueError("Snapshot must contain every benchmark query.")
    return snapshots


def run_configuration(model, model_digest, template, retrieval, benchmark):
    if not model_digest:
        raise ValueError(f"Cannot fingerprint Ollama model {model!r}; pull the model first.")
    return {
        "model": model, "model_digest": model_digest,
        "notebook_prompt_sha256": hashlib.sha256(template.encode()).hexdigest(),
        "generation_options": dict(GENERATION_OPTIONS),
        # Includes corpus fingerprint, retrieval settings, passage text/order and metadata.
        "retrieval_sha256": json_digest(retrieval),
        "benchmark_sha256": json_digest(benchmark),
        "answer_pipeline_sha256": hashlib.sha256(
            Path(__file__).read_bytes()
            + (ROOT / "notebooks/answer_validation.py").read_bytes()
            + (ROOT / "notebooks/retrieval.py").read_bytes()
        ).hexdigest(),
    }


def load_completed(path, config, snapshots):
    if not path.exists():
        return {}
    previous = json.loads(path.read_text())
    previous_config = previous.get("run_config")
    if previous.get("schema_version") != 2 or not isinstance(previous_config, dict):
        raise ValueError("Existing answers lack a verified run configuration. "
                         "Preserve that file and choose a new --output path.")
    if previous.get("run_fingerprint") != json_digest(previous_config):
        raise ValueError("Existing run fingerprint is invalid. Choose a new --output path.")
    if previous_config != config:
        changed = sorted(key for key in previous_config.keys() | config.keys()
                         if previous_config.get(key) != config.get(key))
        raise ValueError(f"Cannot resume: run configuration changed ({', '.join(changed)}). "
                         "Choose a new --output path.")
    completed = {}
    for row in previous["answers"]:
        query_id = row["id"]
        frozen = snapshots.get(query_id)
        if (query_id in completed or frozen is None
                or row["query"] != frozen["query"]
                or row["passages"] != frozen["retrieved_chunks"]
                or row["source_list"] != frozen["source_list"]):
            raise ValueError(f"Saved answer inputs differ from the snapshot: {query_id}")
        completed[query_id] = row
    return completed


def select_queries(benchmark, ids=None, limit=0):
    if ids and limit:
        raise ValueError('Use --ids or --limit, not both.')
    if ids:
        by_id = {q['id']: q for q in benchmark['queries']}
        if len(ids) != len(set(ids)) or any(key not in by_id for key in ids):
            raise ValueError('--ids must contain unique, known benchmark question IDs.')
        return [by_id[key] for key in ids]
    return benchmark['queries'][:limit or None]


def experiment_context(frozen, group_by_paper=False, selection_order=False):
    """Change presentation only; retain frozen passage IDs, text and sources.

    Reconstruct order_by_vector=False from saved reranker scores, including
    reserved distinct-paper slots. Original citation IDs remain stable.
    """
    chunks = [RetrievedChunk(**chunk) for chunk in frozen['retrieved_chunks']]
    if selection_order:
        ranked = sorted(chunks, key=lambda chunk: chunk.score, reverse=True)
        reserved = []
        if needs_multiple_papers(frozen['query']):
            seen = set()
            for chunk in ranked:
                if chunk.paper_id not in seen:
                    reserved.append(chunk)
                    seen.add(chunk.paper_id)
                    if len(seen) == 2:
                        break
        reserved_ids = {chunk.rank for chunk in reserved}
        chunks = reserved + [c for c in ranked if c.rank not in reserved_ids]
    return ResearchRetriever(None).format_context(chunks, group_by_paper=group_by_paper)


def main(args):
    if args.limit < 0:
        raise ValueError("--limit must be nonnegative.")
    retrieval = json.loads(args.retrieval.read_text())
    benchmark_path = ROOT / retrieval.get("benchmark", "evaluation/benchmark.json")
    if args.output.resolve() in {args.retrieval.resolve(), benchmark_path.resolve()}:
        raise ValueError("Answer output must differ from the retrieval and benchmark files.")
    benchmark = json.loads(benchmark_path.read_text())
    ids = getattr(args, 'ids', None)
    selected = select_queries(benchmark, ids, args.limit)
    snapshots = load_snapshot(retrieval, benchmark)
    template = notebook_prompt()
    with urllib.request.urlopen(f"{args.host.rstrip('/')}/api/tags", timeout=30) as response:
        models = json.load(response)["models"]
    model_digest = next((m["digest"] for m in models
                         if m["name"] in {args.model, f"{args.model}:latest"}), None)
    config = run_configuration(args.model, model_digest, template, retrieval, benchmark)
    group_by_paper = getattr(args, 'group_by_paper', False)
    selection_order = getattr(args, 'selection_order', False)
    if selection_order and not retrieval.get('rerank_model'):
        raise ValueError('--selection-order requires saved reranker scores.')
    config['context_presentation'] = {
        'group_by_paper': group_by_paper, 'selection_order': selection_order,
    }
    if ids:
        config['selected_question_ids'] = ids
    self_report = getattr(args, 'confidence', False)
    signals = getattr(args, 'confidence_signals', False)
    if self_report:
        template = confidence_scoring.add_confidence_instructions(template)
        config['notebook_prompt_sha256'] = hashlib.sha256(template.encode()).hexdigest()
    if self_report or signals:
        config['confidence'] = {'self_report': self_report, 'signals': signals}
    completed = load_completed(args.output, config, snapshots)
    focused_formatter = ResearchRetriever(None, rerank_model=retrieval.get("rerank_model"))
    for item in selected:
        if item["id"] in completed:
            continue
        frozen = snapshots[item["id"]]
        chunks = [RetrievedChunk(**chunk) for chunk in frozen["retrieved_chunks"]]
        start = time.monotonic()
        context = ""
        if not chunks:
            draft, response, answer, kind = "", {}, ABSTENTION, "abstention"
        elif asks_which_papers(item["query"]):
            draft, response = "", {}
            answer = paper_search_answer(chunks, item["query"])
            kind = "abstention" if answer == ABSTENTION else "paper_matches"
        else:
            # Focused excerpts need the saved reranker; otherwise replay the
            # frozen passages, optionally regrouped (same citation IDs either way).
            context = (focused_formatter.format_focused_context(item["query"], chunks)
                       if needs_focused_context(item["query"]) and focused_formatter.rerank_model
                       else experiment_context(frozen, group_by_paper, selection_order))
            prompt = template.format(context=context, question=item["query"])
            response = (ask_ollama(prompt, args.model, args.host, top_logprobs=5) if signals
                        else ask_ollama(prompt, args.model, args.host))
            draft = response["response"].strip()
            # Remove a self-reported confidence line first so source checks never see "80%".
            body, stated = (confidence_scoring.split_confidence(draft) if self_report
                            else (draft, None))
            answer = attach_evidence(body, chunks, item["query"])
            kind = "abstention" if answer == ABSTENTION else "answer"
        draft_answer = answer
        draft_issues = answer_issues(answer, chunks)
        if draft_issues:
            answer = ("I could not verify a cited answer. Here are source matches to inspect:\n\n"
                      + paper_search_answer(chunks, item["query"]))
            kind = "source_review"
        extra = {}
        if self_report:
            extra["self_reported_confidence"] = stated if draft else None
        if signals:
            extra["confidence_signals"] = collect_signals(
                item["query"], draft_answer, chunks, context, response, args, kind)
        completed[item["id"]] = {
            "id": item["id"], "query": item["query"],
            "answer": answer, "response_kind": kind,
            "draft": draft,
            "draft_issues": draft_issues,
            "generation_context": context,
            "remaining_issues": answer_issues(answer, chunks),
            "claim_support_status": "not_evaluated",
            "source_list": frozen["source_list"],
            "passages": frozen["retrieved_chunks"],
            "seconds": round(time.monotonic() - start, 1),
            "prompt_tokens": response.get("prompt_eval_count"),
            "answer_tokens": response.get("eval_count"),
            **extra,
        }
        save_answers(args.output, config, args.retrieval, benchmark, completed)
        print(f"{item['id']}: {completed[item['id']]['seconds']}s, "
              f"{completed[item['id']]['answer_tokens']} output tokens", flush=True)
    save_answers(args.output, config, args.retrieval, benchmark, completed)
    print(f"Saved {len(completed)} answers to {args.output}")


def collect_signals(question, draft_answer, chunks, context, response, args, kind):
    """Confidence inputs for calibration: relevance logits, token and self-check signals.

    Signals describe the model's draft (before any source-review fallback), so
    labels can be assigned to what the model actually claimed.
    """
    logits = confidence_scoring.cross_encoder_logits(question, chunks, allow_download=True)
    raw = confidence_scoring.compact_logprobs(response.get("logprobs")) if response else None
    check_raw = None
    if response and kind != "abstention":
        check = ask_ollama(
            confidence_scoring.self_check_prompt(question, context, draft_answer), args.model, args.host,
            options={"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 24}, top_logprobs=10)
        check_raw = {"response": check.get("response", ""),
                     "logprobs": confidence_scoring.compact_logprobs(check.get("logprobs"))}
    return {"draft_answer": draft_answer, "retrieval_logits": logits,
            "logprobs": raw, "self_check_response": check_raw}


def save_answers(path, config, retrieval_path, benchmark, completed):
    """Replace the checkpoint atomically so interruption cannot truncate it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "schema_version": 2, "run_config": config,
        "run_fingerprint": json_digest(config),
        "model": config["model"], "model_digest": config["model_digest"],
        "notebook_prompt_sha256": config["notebook_prompt_sha256"],
        "retrieval_result": str(retrieval_path.resolve()),
        "benchmark": benchmark,
        "answers": list(completed.values()),
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(json.dumps(result, indent=2) + "\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--host", default="http://127.0.0.1:11434")
    parser.add_argument("--output", type=Path,
                        default=ROOT / "evaluation/results/answers.json")
    parser.add_argument("--retrieval", type=Path,
                        default=ROOT / "evaluation/results/retrieval.json")
    parser.add_argument("--limit", type=int, default=0,
                        help="Run only the first N questions (0 = all)")
    parser.add_argument('--ids', nargs='+', help='Generate only these benchmark question IDs, in this order')
    parser.add_argument('--group-by-paper', action='store_true', help='Group frozen passages under paper headings')
    parser.add_argument('--selection-order', action='store_true', help='Use saved reranker scores and reserved paper slots instead of vector order')
    parser.add_argument('--confidence', action='store_true',
                        help='Ask the model for a 0-100%% self-reported confidence line (RLCR-style) and save it')
    parser.add_argument('--confidence-signals', action='store_true',
                        help='Save token log-probabilities, a P(True) self-check and passage relevance for calibration')
    main(parser.parse_args())
