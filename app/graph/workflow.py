"""LangGraph wiring: redact → injection → retrieve → investigate → decide → gate → finalize | escalate."""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from app.graph.nodes import GraphState, VerdictNodes, traced

PIPELINE = (
    "redact_input",
    "detect_injection",
    "retrieve_context",
    "investigate",
    "decide",
    "confidence_gate",
)


def _next_or_escalate(next_node: str) -> Any:
    def route(state: GraphState) -> str:
        return "escalate" if state.get("error") else next_node

    return route


def _after_retrieve(state: GraphState) -> str:
    # Injection: do not send attacker-controlled text to the model at all; escalate with the evidence found.
    return "escalate" if state.get("error") or state.get("injection_markers") else "investigate"


def _after_gate(state: GraphState) -> str:
    return "escalate" if state.get("error") or state.get("escalation_reason") else "finalize"


def build_graph(nodes: VerdictNodes) -> Any:
    graph = StateGraph(GraphState)
    for name in (*PIPELINE, "finalize", "escalate"):
        node: Any = traced(name, getattr(nodes, name), nodes.redactor)
        graph.add_node(name, node)

    graph.add_edge(START, "redact_input")
    graph.add_conditional_edges("redact_input", _next_or_escalate("detect_injection"))
    graph.add_conditional_edges("detect_injection", _next_or_escalate("retrieve_context"))
    graph.add_conditional_edges("retrieve_context", _after_retrieve)
    graph.add_conditional_edges("investigate", _next_or_escalate("decide"))
    graph.add_conditional_edges("decide", _next_or_escalate("confidence_gate"))
    graph.add_conditional_edges("confidence_gate", _after_gate)
    graph.add_conditional_edges("finalize", _next_or_escalate(END))
    graph.add_edge("escalate", END)
    return graph.compile()
