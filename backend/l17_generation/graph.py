"""RAG graph — guard → transform → retrieve (ACL) → rerank → assemble → generate.

Quick: raw query, dense-30 → remote rerank → top-5. Deep: multi-query + HyDE +
step-back + decomposition → dense-50 each → RRF fuse → remote rerank →
top-10. Sync invoke, cache wraps outside. No local model fallbacks.
"""
import logging
from typing import TypedDict

from backend import l07_storage as store
from backend.l08_freshness.store import meta_conn, jdump
from backend.config import settings
from backend.l09_toggle.mode import resolve
from backend.l11_transforms.transforms import decompose, hyde, multi_query, rrf_fuse, step_back
from backend.l12_agents.agents import graph_agent, image_agent, sql_agent, vector_agent
from backend.l13_rerank.cascade import cascade
from backend.l14_security.acl import groups_filter
from backend.l14_security.injection import confident, screen
from backend.l14_security.nemo import screen_nemo
from backend.l16_assembly.prompt import assemble
from backend.l17_generation.llm import get_llm
from backend.l19_cache import cache as qcache
from backend.observability import langfuse as lf

_logger = logging.getLogger(__name__)


class RAGState(TypedDict, total=False):
    query: str
    top_k: int
    groups: list[str]
    mode: str
    mode_override: str | None
    user_id: int | None
    queries: list[str]
    hits: list[dict]
    prompt: str
    cites: list[str]
    contexts: list[str]
    answer: str
    blocked: str | None
    verification: dict


def guard(s: RAGState) -> dict:
    reason = screen(s["query"])
    if not reason:
        reason = screen_nemo(s["query"])
    if reason:
        return {"blocked": reason}
    return {"mode": resolve(s.get("groups", []), s.get("mode_override"))}


def transform(s: RAGState) -> dict:
    """Deep only: memory rewrite → multi-query + HyDE + step-back + decomposition."""
    if s.get("blocked") or s["mode"] == "quick":
        return {"queries": [s["query"]]}
    from backend.l10_memory.memory import rewrite_with_memory

    with lf.stage("rewrite-query", input=lf.query_input(s["query"]),
                  metadata={"mode": s.get("mode")}) as span:
        q = rewrite_with_memory(s["query"], s.get("user_id"))
        queries = [q, *multi_query(q), hyde(q), step_back(q)]
        for step in decompose(q):
            if step != q and step not in queries:
                queries.append(step)
        lf.update(span, output={"query_count": len(queries)})
        return {"queries": queries}


def retrieve(s: RAGState) -> dict:
    """Quick: single dense pass. Deep: per-query dense + vector/graph/SQL agents, RRF-fused."""
    if s.get("blocked"):
        return {"hits": []}
    n = 30 if s["mode"] == "quick" else 50
    groups = s.get("groups", [])
    with lf.stage("retrieve-context", as_type="retriever",
                  input=lf.query_input(s["query"]),
                  metadata={"mode": s["mode"], "result_limit": n,
                            "acl_groups": groups}) as span:
        if s["mode"] == "quick":
            hits = store.search(s["query"], n, groups_filter(groups))
            lf.update(span, output={"hit_count": len(hits)})
            return {"hits": hits}
        lists = [store.search(q, n, groups_filter(groups))
                 for q in s.get("queries", [s["query"]])]
        lists.append(vector_agent(s["query"], groups, n))
        lists.append(graph_agent(s["query"], groups, 10))
        lists.append(sql_agent(s["query"], groups, 5))
        lists.append(image_agent(s["query"], groups, 5))
        try:
            from backend.L06_sparse.bm25 import search as bm25_search

            lists.append(bm25_search(s["query"], 20, groups))
        except Exception as e:
            _logger.warning("BM25 leg failed — continuing without it: %s", e)
        try:
            from backend.L06_sparse.splade import search as splade_search

            lists.append(splade_search(s["query"], 20, groups))
        except Exception as e:
            _logger.warning("SPLADE leg failed — continuing without it: %s", e)
        hits = rrf_fuse([leg for leg in lists if leg])[:n]
        lf.update(span, output={"hit_count": len(hits), "legs": len(lists)})
        return {"hits": hits}


def rerank_step(s: RAGState) -> dict:
    if s.get("blocked"):
        return {}
    with lf.stage("rerank-candidates", input=lf.query_input(s["query"]),
                  metadata={"mode": s["mode"],
                            "candidates": len(s.get("hits", []))}) as span:
        hits = cascade(s["query"], s.get("hits", []), s["mode"])
        if not confident(hits):
            reason = "low retrieval confidence — insufficient context"
            lf.update(span, output={"hit_count": 0, "blocked": True},
                      level="WARNING", status_message=reason)
            return {"hits": [], "blocked": reason}
        lf.update(span, output={"hit_count": len(hits)})
        return {"hits": hits}


def assemble_step(s: RAGState) -> dict:
    if s.get("blocked"):
        return {"prompt": "", "cites": [], "contexts": []}
    hits = s.get("hits", [])
    cites = []
    for h in hits:  # full provenance even when contexts get compressed
        tag = f"[{h.get('doc', '?')}#{h.get('chunk_id', 0)}]"
        if tag not in cites:
            cites.append(tag)
    if s.get("mode") == "deep" and hits:
        from backend.l15_compression.compress import compress_hits

        hits = compress_hits(s["query"], hits, budget_chars=5500)
    prompt, _ = assemble(s["query"], hits)
    return {"prompt": prompt, "cites": cites,
            "contexts": [h["text"] for h in hits]}


def generate(s: RAGState) -> dict:
    """Self-RAG-lite (deep): draft → critique uncited claims → single revision."""
    if s.get("blocked"):
        return {"answer": f"I can't answer that: {s['blocked']}."}
    with lf.stage("generate-answer", input=lf.prompt_input(s["prompt"]),
                  metadata={"mode": s.get("mode")}) as span:
        llm = get_llm()
        msg = llm.invoke(s["prompt"])
        text = msg.content if isinstance(msg.content, str) else str(msg.content)
        if s.get("mode") == "deep" and s.get("cites"):
            crit = llm.invoke(
                "Review this answer against its context. Every factual sentence must cite a "
                "source by repeating an exact tag from the context like [name#chunk]; "
                "never [doc#N] or [doc#chunk]. If any factual sentence lacks one, reply "
                "REVISE: followed by the corrected answer; else reply OK.\nAnswer:\n" + text)
            ctext = crit.content if isinstance(crit.content, str) else str(crit.content)
            if ctext.strip().upper().startswith("REVISE:"):
                text = ctext.strip()[len("REVISE:"):].strip() or text
        lf.update(span, output=lf.answer_output(text, s.get("cites", [])),
                  metadata={"cites": len(s.get("cites", []))})
        return {"answer": text}


def verify_step(s: RAGState) -> dict:
    """Deep only: HHEM sentence labels over the final answer."""
    if s.get("blocked") or s.get("mode") != "deep":
        return {"verification": {"labels": [], "supported_ratio": -1.0}}
    from backend.l18_verification.verify import verify

    with lf.stage("verify-answer", as_type="evaluator",
                  input={"answer": lf.safe_text(s.get("answer", "")),
                         "contexts": lf.safe_text(s.get("contexts", []))},
                  metadata={"mode": s.get("mode")}) as span:
        result = verify(s.get("answer", ""), s.get("contexts", []))
        lf.update(span, output=result)
        return {"verification": result}


def _invoke(state: dict) -> dict:
    """Linear pipeline: every step sees the merged state so far (was a langgraph StateGraph)."""
    s = dict(state)
    for step in (guard, transform, retrieve, rerank_step, assemble_step, generate, verify_step):
        s.update(step(s))
    return s


def answer(query: str, top_k: int = 5, groups: list[str] | None = None,
           mode_override: str | None = None, user_id: int | None = None,
           _retried: bool = False) -> tuple[str, list[str], list[str], str, bool, dict]:
    """Returns (answer, cites, contexts, mode, cache_hit, verification).

    CRAG loop: a confidence refusal in deep mode retries once with a
    step-back (broader) query before giving up. ACL is never relaxed.
    """
    groups = groups or []
    mode = resolve(groups, mode_override)
    try:
        hit = qcache.lookup(query, mode, groups)
    except Exception as e:
        _logger.warning("answer cache lookup failed — continuing uncached: %s", e)
        hit = None
    if hit is not None:
        return hit[0], hit[1], [], mode, True, {"labels": [], "supported_ratio": -1.0}
    state = {"query": query, "top_k": top_k, "groups": groups,
             "mode_override": mode_override, "user_id": user_id}
    out = _invoke(state)
    if (out.get("blocked", "").startswith("low retrieval confidence")
            and mode == "deep" and not _retried):
        retry_q = step_back(query)
        if retry_q != query:
            return answer(retry_q, top_k, groups, mode_override, user_id, True)
    text, cites = out.get("answer", ""), out.get("cites", [])
    if not out.get("blocked"):
        try:
            qcache.store(query, out.get("mode", mode), groups, text, cites)
        except Exception as e:
            _logger.warning("answer cache store failed — answer still returned: %s", e)
        if user_id:
            try:
                from backend.l14_security.auth import _ph_n

                con = meta_conn(settings.db_path)
                try:
                    ph = _ph_n(con, 7)
                    con.execute(
                        f"INSERT INTO conversations(user_id, query, answer, mode, score, contexts_json, citations_json) VALUES ({ph})",
                        (user_id, query, text, out.get("mode", mode), 0.0, jdump(out.get("contexts", [])), jdump(cites)))
                    con.commit()
                finally:
                    con.close()
            except Exception as e:
                _logger.warning("conversation persistence failed: %s", e)
    return (text, cites, out.get("contexts", []), out.get("mode", mode), False,
            out.get("verification", {"labels": [], "supported_ratio": -1.0}))
