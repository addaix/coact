"""One JSON reader for LLM replies, and one model map for the framework backends."""

import pytest

from coact import AgentDefinition
from coact._runnable import SELECTOR_MODELS
from coact.llm import structured
from coact.realize_crewai import DEFAULT_MODEL_MAP as CREWAI, RunnableCrewAIAgent
from coact.realize_langgraph import DEFAULT_MODEL_MAP as LANGGRAPH
from coact.realize_langgraph import RunnableLLMGraphAgent
from coact.realize_litellm import DEFAULT_MODEL_MAP as LITELLM, RunnableLLMAgent
from coact.util import parse_json_reply


def test_structured_reads_past_braces_in_prose():
    asked = []

    def llm(prompt):
        asked.append(prompt)
        return 'I filled in {name} and {age}.\n{"name": "Ann"}'

    assert structured("Who?", {"type": "object"}, llm=llm) == {"name": "Ann"}
    assert len(asked) == 1  # no second, paid try


@pytest.mark.parametrize(
    "reply, value",
    [
        ('{"a": 1}', {"a": 1}),
        ("42", 42),
        ("```\n42\n```", 42),
        ("It is ```42```.", None),
        ("```json\n[1, 2]\n```", [1, 2]),
        ('```json{"a": 1}```', {"a": 1}),
        ('First ```{bad}``` then ```json\n{"a": 1}\n```', {"a": 1}),
        ('```json\n{"a": "use ``` here"}\n```', {"a": "use ``` here"}),
        ('{x} [y] {"a": [1]} {"b": 2}', {"a": [1]}),
        ('{"a": {"b": 1}', None),  # cut off: the inner object is not the answer
        ('[{"a": 1}, {"b"', None),
        ("{found: [1, 2]}", None),
        ("no json", None),
        ("", None),
        (None, None),
    ],
)
def test_the_value_in_a_reply(reply, value):
    assert parse_json_reply(reply) == value


def test_only_objects_when_asked():
    reply = 'See [1]. ```json\n[2]\n``` {"a": 1}'
    assert parse_json_reply(reply) == [2]
    assert parse_json_reply(reply, objects_only=True) == {"a": 1}
    assert parse_json_reply("[2]", objects_only=True) is None


def test_the_backends_mean_the_same_models():
    assert LITELLM == CREWAI
    assert {k: v.replace(":", "/", 1) for k, v in LANGGRAPH.items()} == LITELLM
    assert (
        set(LITELLM) == set(SELECTOR_MODELS) == {"haiku", "sonnet", "opus", "inherit"}
    )


@pytest.mark.parametrize("runnable", [RunnableCrewAIAgent, RunnableLLMGraphAgent])
def test_tools_are_split_the_same_way(runnable):
    agent = AgentDefinition(name="x", description="d", tools=["a", "b"])
    assert runnable(agent)._resolve_tools() == ([], [])
    assert runnable(agent, tools_map={"a": len})._resolve_tools() == ([len], ["b"])


def test_the_positional_order_of_the_fields_is_kept():
    agent = AgentDefinition(name="x", description="d", model="sonnet")
    made = RunnableLLMAgent(agent, {"sonnet": "p/m"}, "p/default", len, False)
    assert (made.resolve_model(), made.completion) == ("p/m", len)
    assert not made.use_response_format
