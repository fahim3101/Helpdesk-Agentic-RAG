import logging
from functools import partial
from typing import Literal
from ddgs import DDGS
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import StateGraph, START, END
from app.core.config import get_settings
from app.core.guardrails import safe_refusal, validate_input, validate_output
from app.rag.state import AgentState, RouteDecision, EvidenceGrade
from app.rag.vectorstore import get_retriever

logger = logging.getLogger(__name__)
settings = get_settings()

_llms: dict = {}
_groq_llm = None

def _gemini_llm(api_key: str):
    if api_key not in _llms:
        _llms[api_key] = ChatGoogleGenerativeAI(
            model=settings.gemini_model,
            temperature=0,
            google_api_key=api_key,
        )
    return _llms[api_key]

def llm():
    """Round-robin Gemini key — multiple GOOGLE_API_KEYS ভাগ করে use হবে."""
    from app.core.keypool import next_google_key

    return _gemini_llm(next_google_key())

def groq_llm():
    """Optional free fallback (console.groq.com, no card)."""
    global _groq_llm
    if _groq_llm is None:
        from langchain_groq import ChatGroq
        from app.core.keypool import groq_key

        key = groq_key()
        if not key:
            raise RuntimeError("No GROQ_API_KEY configured")
        _groq_llm = ChatGroq(
            model=settings.groq_model,
            temperature=0,
            api_key=key,
        )
    return _groq_llm

def add_trace(state: AgentState, message: str):
    return [*state.get("trace", []), message]

def _text(content) -> str:
    """Gemini 3.x content list ([{type:'text',...}]) hole plain string e ano."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict) and "text" in b:
                parts.append(b["text"])
            else:
                parts.append(getattr(b, "text", str(b)))
        return "".join(parts)
    return str(content)

def route_question(llm_provider, state: AgentState):
    router = llm_provider().with_structured_output(RouteDecision)
    decision = router.invoke(f"""
You route messages for an enterprise IT support assistant.
Use kb for questions about company IT policies, VPN, password reset, MFA, laptop setup,
software access, security, email, devices, troubleshooting, or technology support.
Use direct only for greetings, thanks, or casual chat that needs no company knowledge.
Question: {state['question']}
Return valid JSON like {{"route":"kb"}}.
""")
    return {"source_used": decision.route, "trace": add_trace(state, f"Router → {decision.route.upper()}")}

def route_after_router(state: AgentState) -> Literal["retrieve_kb", "direct_answer"]:
    return "retrieve_kb" if state["source_used"] == "kb" else "direct_answer"

def retrieve_kb(state: AgentState):
    docs = get_retriever().invoke(state["current_query"])
    return {"kb_docs": docs, "trace": add_trace(state, f"Private KB retrieval → {len(docs)} chunks")}

def grade_kb(llm_provider, state: AgentState):
    grader = llm_provider().with_structured_output(EvidenceGrade)
    context = "\n\n".join(f"Source: {d.metadata.get('source','unknown')}\n{d.page_content}" for d in state["kb_docs"])
    grade = grader.invoke(f"""
You grade evidence for an enterprise IT support assistant.
Question: {state['question']}
Private company KB evidence:\n{context}
Return good only if the evidence is sufficient to answer confidently and specifically.
Otherwise return weak. JSON: {{"grade":"good"}} or {{"grade":"weak"}}.
""")
    return {"kb_grade": grade.grade, "trace": add_trace(state, f"KB evidence grade → {grade.grade.upper()}")}

def after_kb(state: AgentState) -> Literal["generate_from_kb", "search_web"]:
    return "generate_from_kb" if state["kb_grade"] == "good" else "search_web"

def search_web(state: AgentState):
    # 100% free, no API key: DuckDuckGo. The free endpoint rate-limits
    # often (HTTP 202/403/429), so treat any failure as "no results" and
    # let grade_web -> rewrite/insufficient handle it instead of 500ing.
    lines, citations = [], []
    try:
        with DDGS() as ddgs:
            for item in ddgs.text(state["current_query"], max_results=5):
                title, url, content = item.get("title", ""), item.get("href", ""), item.get("body", "")
                lines.append(f"Title: {title}\nURL: {url}\nContent: {content}")
                citations.append({"title": title or url, "url": url, "type": "web"})
    except Exception as exc:
        logger.warning("Web search failed (degrading to no results): %s", exc)
    if not lines:
        lines.append("No web results found.")
        trace_msg = "Web fallback → search unavailable, no results"
    else:
        trace_msg = f"Web fallback → DuckDuckGo search ({len(lines)} results)"
    return {
        "web_results": "\n\n".join(lines),
        "citations": citations,
        "source_used": "web",
        "trace": add_trace(state, trace_msg),
    }

def grade_web(llm_provider, state: AgentState):
    grader = llm_provider().with_structured_output(EvidenceGrade)
    grade = grader.invoke(f"""
Question: {state['question']}
Web evidence:\n{state['web_results']}
Return good if the evidence is sufficient and directly relevant; otherwise weak.
Return valid JSON like {{"grade":"good"}}.
""")
    return {"web_grade": grade.grade, "trace": add_trace(state, f"Web evidence grade → {grade.grade.upper()}")}

def after_web(state: AgentState) -> Literal["generate_from_web", "rewrite_query", "insufficient"]:
    if state["web_grade"] == "good":
        return "generate_from_web"
    if state["retry_count"] < settings.max_retries:
        return "rewrite_query"
    return "insufficient"

def rewrite_query(llm_provider, state: AgentState):
    raw = llm_provider().invoke(f"""
Rewrite this IT support question for better private knowledge retrieval and vendor web search.
Preserve intent, add useful technical keywords, do not answer, return only the query.
Question: {state['question']}
""").content
    rewritten = _text(raw).strip()
    return {
        "current_query": rewritten,
        "retry_count": state["retry_count"] + 1,
        "trace": add_trace(state, f"Query rewrite → {rewritten}"),
    }

def generate_from_kb(llm_provider, state: AgentState):
    context = "\n\n".join(f"[Source: {d.metadata.get('source','unknown')}]\n{d.page_content}" for d in state["kb_docs"])
    answer = llm_provider().invoke(f"""
You are an enterprise IT support copilot. Answer ONLY from the private company KB below.
Be concise, actionable, and safe. If steps are present, present them clearly.
Do not invent policy details. Mention that the answer is based on the company's private knowledge base.
Question: {state['question']}\n\nPrivate KB:\n{context}
""").content
    answer = _text(answer)
    ok, msg = validate_output(answer)
    if not ok:
        answer = safe_refusal(state["question"])
        return {
            "answer": answer,
            "source_used": "insufficient_evidence",
            "citations": [],
            "trace": add_trace(state, f"Output guardrail → {msg}"),
        }

    citations = []
    seen = set()
    for d in state["kb_docs"]:
        src = d.metadata.get("source", "Private KB")
        if src not in seen:
            seen.add(src)
            citations.append({"title": src.split("/")[-1], "url": "", "type": "private_kb"})
    return {"answer": answer, "source_used": "private_kb", "citations": citations, "trace": add_trace(state, "Answer generation → PRIVATE KB")}

def generate_from_web(llm_provider, state: AgentState):
    answer = llm_provider().invoke(f"""
You are an enterprise IT support copilot. The private company KB was insufficient.
Answer ONLY from the web evidence below. Clearly say this is external web information and may need IT validation before changing company-managed systems.
Question: {state['question']}\n\nWeb evidence:\n{state['web_results']}
""").content
    answer = _text(answer)
    ok, msg = validate_output(answer)
    if not ok:
        answer = safe_refusal(state["question"])
        return {
            "answer": answer,
            "source_used": "insufficient_evidence",
            "trace": add_trace(state, f"Output guardrail → {msg}"),
        }
    return {"answer": answer, "source_used": "web_search", "trace": add_trace(state, "Answer generation → WEB SEARCH")}

def direct_answer(llm_provider, state: AgentState):
    raw = llm_provider().invoke(f"Respond briefly and naturally to: {state['question']}").content
    answer = _text(raw)
    ok, msg = validate_output(answer)
    if not ok:
        answer = safe_refusal(state["question"])
        return {
            "answer": answer,
            "source_used": "direct",
            "trace": add_trace(state, f"Output guardrail → {msg}"),
        }
    return {"answer": answer, "source_used": "direct", "trace": add_trace(state, "Direct response → no retrieval")}

def insufficient(state: AgentState):
    return {
        "answer": "I couldn't find enough reliable evidence in the company knowledge base or external search to answer confidently. Please contact the IT help desk or provide more details.",
        "source_used": "insufficient_evidence",
        "trace": add_trace(state, "Stopped → insufficient reliable evidence"),
    }

# Nodes that call the LLM. They receive the provider as their first argument
# so a graph can be bound to Gemini or Groq at build time.
LLM_NODES = frozenset({
    "route_question",
    "grade_kb",
    "grade_web",
    "rewrite_query",
    "generate_from_kb",
    "generate_from_web",
    "direct_answer",
})


def build_graph(llm_provider):
    """Compile the workflow bound to a specific LLM provider.

    The provider is bound at build time instead of being swapped at call
    time, so the Gemini graph and the Groq fallback graph can run
    concurrently in FastAPI's threadpool without one request restoring a
    module global underneath another request that is still running.
    """
    graph = StateGraph(AgentState)
    for name, fn in {
        "route_question": route_question,
        "retrieve_kb": retrieve_kb,
        "grade_kb": grade_kb,
        "search_web": search_web,
        "grade_web": grade_web,
        "rewrite_query": rewrite_query,
        "generate_from_kb": generate_from_kb,
        "generate_from_web": generate_from_web,
        "direct_answer": direct_answer,
        "insufficient": insufficient,
    }.items():
        graph.add_node(name, partial(fn, llm_provider) if name in LLM_NODES else fn)

    graph.add_edge(START, "route_question")
    graph.add_conditional_edges("route_question", route_after_router, {
        "retrieve_kb": "retrieve_kb", "direct_answer": "direct_answer"
    })
    graph.add_edge("retrieve_kb", "grade_kb")
    graph.add_conditional_edges("grade_kb", after_kb, {
        "generate_from_kb": "generate_from_kb", "search_web": "search_web"
    })
    graph.add_edge("search_web", "grade_web")
    graph.add_conditional_edges("grade_web", after_web, {
        "generate_from_web": "generate_from_web", "rewrite_query": "rewrite_query", "insufficient": "insufficient"
    })
    graph.add_edge("rewrite_query", "retrieve_kb")
    graph.add_edge("generate_from_kb", END)
    graph.add_edge("generate_from_web", END)
    graph.add_edge("direct_answer", END)
    graph.add_edge("insufficient", END)
    return graph.compile()

# Two independently compiled graphs: one bound to Gemini, one bound to the
# Groq fallback. Neither mutates shared module state, so concurrent requests
# cannot swap the provider out from under each other.
agent_graph = build_graph(llm)
_groq_graph = None


def get_groq_graph():
    """Lazily compile the Groq-bound graph (needs GROQ_API_KEY at call time)."""
    global _groq_graph
    if _groq_graph is None:
        _groq_graph = build_graph(groq_llm)
    return _groq_graph


def _is_quota_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        s in msg
        for s in ("429", "quota", "exhausted", "rate limit", "rate-limit", "ratelimit", "503", "overloaded")
    )


def ask(question: str):
    ok, error = validate_input(question)
    if not ok:
        raise ValueError(error)

    initial: AgentState = {
        "question": question,
        "current_query": question,
        "kb_docs": [],
        "web_results": "",
        "kb_grade": "",
        "web_grade": "",
        "answer": "",
        "source_used": "",
        "retry_count": 0,
        "trace": [],
        "citations": [],
    }
    from app.core.keypool import google_keys, groq_key

    # Try each Gemini key in turn on quota errors, then Groq fallback.
    n_keys = max(len(google_keys()), 1)
    last_exc = None
    for _ in range(n_keys):
        try:
            return agent_graph.invoke(initial)
        except Exception as exc:
            last_exc = exc
            if not _is_quota_error(exc):
                raise
            logger.warning("Gemini quota hit, rotating key: %s", exc)
    # Sab Gemini key sesh -> free Groq fallback (separate graph, no globals touched)
    if groq_key():
        try:
            return get_groq_graph().invoke(initial)
        except Exception as exc:
            last_exc = exc
    raise last_exc
