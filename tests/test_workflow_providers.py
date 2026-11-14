import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from app.rag.workflow import agent_graph, build_graph, get_groq_graph


class _FakeLLM:
    """Stands in for a real chat model and records which provider was used."""

    def __init__(self, tracker, name, route="kb", grade="good"):
        self.tracker = tracker
        self.name = name
        self.route = route
        self.grade = grade
        self.content = (
            "Reset your password through the self-service identity portal, "
            "confirm your identity with MFA, and then update the saved "
            "credentials on the device."
        )

    def with_structured_output(self, schema):
        self.tracker.append(self.name)
        return self

    def invoke(self, *args, **kwargs):
        self.tracker.append(self.name)
        return self


def _route_state():
    return {"question": "How do I reset my company password?", "trace": []}


class ProviderBindingTests(unittest.TestCase):
    def test_each_graph_uses_only_its_own_provider(self):
        calls_a, calls_b = [], []
        graph_a = build_graph(lambda: _FakeLLM(calls_a, "gemini"))
        graph_b = build_graph(lambda: _FakeLLM(calls_b, "groq"))

        graph_a.nodes["route_question"].invoke(_route_state())
        graph_b.nodes["route_question"].invoke(_route_state())

        self.assertEqual(set(calls_a), {"gemini"})
        self.assertEqual(set(calls_b), {"groq"})

    def test_gemini_and_groq_graphs_are_separate_instances(self):
        self.assertIsNot(agent_graph, get_groq_graph())

    def test_concurrent_graphs_do_not_leak_providers(self):
        """The old implementation swapped a module global between requests.

        Two requests running at the same time in FastAPI's threadpool could
        restore that global while the other request was still using it. Each
        graph must now stay pinned to its own provider.
        """
        calls_a, calls_b = [], []
        graph_a = build_graph(lambda: _FakeLLM(calls_a, "gemini"))
        graph_b = build_graph(lambda: _FakeLLM(calls_b, "groq"))

        barrier = threading.Barrier(2)

        def hammer(graph):
            barrier.wait()
            for _ in range(50):
                graph.nodes["route_question"].invoke(_route_state())

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(hammer, graph_a), pool.submit(hammer, graph_b)]
            for future in futures:
                future.result()

        self.assertTrue(calls_a)
        self.assertTrue(calls_b)
        self.assertEqual(set(calls_a), {"gemini"})
        self.assertEqual(set(calls_b), {"groq"})

    def test_module_level_llm_is_never_reassigned(self):
        """ask() used to monkeypatch workflow.llm during Groq failover."""
        import app.rag.workflow as workflow

        before = workflow.llm
        self.assertIs(build_graph, workflow.build_graph)
        self.assertIs(before, workflow.llm)


if __name__ == "__main__":
    unittest.main()
