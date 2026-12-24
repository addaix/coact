"""One JSON reader for LLM replies, and one model map for the framework backends."""

import time
from types import SimpleNamespace

import pytest

from coact import AgentDefinition, ReturnContract, realize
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
        ("```42```", 42),
        ("```true```", True),
        ("It is ```42```.", None),
        ("```json\n[1, 2]\n```", [1, 2]),
        ('```json{"a": 1}```', {"a": 1}),
        ('First ```{bad}``` then ```json\n{"a": 1}\n```', {"a": 1}),
        ('```json\n{"a": "use ``` here"}\n```', {"a": "use ``` here"}),
        ('{x} [y] {"a": [1]} {"b": 2}', {"a": [1]}),
        ('{"a": {"b": 1}', None),  # cut off: the inner object is not the answer
        ('[{"a": 1}, {"b"', None),
        ("{found: [1, 2]}", None),
        ('x in [0, 1). Answer: {"a": 1}', {"a": 1}),
        ('Sorry :[ here: {"a": 1}', {"a": 1}),
        ('Here: {"a": "x ```{}``` y"}', {"a": "x ```{}``` y"}),
        ('{"doc": "use ```json {} ``` here", "b": ', None),
        pytest.param("[" * 100_000 + "]" * 100_000, None, id="nested"),
        ('Start with `{"`:\n```json\n{"a": 1}\n```', {"a": 1}),
        ('For x in [0, 1):\n```\n{"a": 1}\n```\nnot (1, 2].', {"a": 1}),
        ("[0, 1) " * 21 + '\n```json\n{"a": 1}\n```', {"a": 1}),
        ('```json\n{"a": {"b": 1},\n', None),
        ('{"a": 1}\n\nFor instance:\n```json\n{"x": 2}\n```', {"a": 1}),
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
    for reply in ("[2]", '[{"a": 1}, {"b": 2}]', '[{"a": 1}, {"b"'):
        assert parse_json_reply(reply, objects_only=True) is None


@pytest.mark.parametrize(
    "reply",
    [
        '```json\n{"a": 1,' + "\n" * 40_000,
        "```" + "x" * 40_000,
        "[ a " * 10_000,
        "{ a " * 10_000,
        "{a} " * 100_000,
        "```json\n{\n" * 8_000 + "}\n" * 8_000,
        '```json\n{"a\n' * 10_000,
        "``` " * 10_000,
    ],
    ids=lambda reply: repr(reply[:12]),  # Windows allows no long ones
)
def test_a_long_reply_without_a_value_is_read_fast(reply):
    start = time.perf_counter()
    assert parse_json_reply(reply + "x") is None
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    "schema, wants",
    [
        ({"type": "object"}, True),
        ({"type": ["object"]}, True),
        ({"properties": {}}, True),
        ({"$ref": "#/$defs/Node", "$defs": {"Node": {"type": "object"}}}, True),
        ({"$ref": "#/$defs/N", "$defs": {"N": {"$ref": "#/$defs/N"}}}, False),
        ({"$ref": "#/$defs/N", "$defs": {"N": True}}, False),
        ({"$ref": "#/$defs/N", "$defs": []}, False),
        ({"$ref": 3}, False),
        (True, False),
        ({"type": "array"}, False),
        ({"type": ["object", "null"]}, False),
        ({}, False),
    ],
)
def test_which_contracts_ask_for_an_object(schema, wants):
    contract = ReturnContract(json_schema=schema)
    agent = AgentDefinition(name="x", description="d", returns=contract)
    assert RunnableLLMAgent(agent)._wants_object() is wants


@pytest.mark.parametrize("backend", ["litellm", "crewai", "langgraph"])
def test_an_object_contract_passes_over_a_footnote(backend):
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    agent = AgentDefinition(
        name="x", description="d", returns=ReturnContract(json_schema=schema)
    )
    reply = 'As in [1]: {"a": 1}'
    how = {
        "litellm": {"completion": lambda **_: _litellm_reply(reply)},
        "crewai": {"runner": lambda **_: SimpleNamespace(raw=reply, pydantic=None)},
        "langgraph": {
            "factory": lambda **_: None,
            "runner": lambda *_: {"messages": [{"content": reply}]},
        },
    }
    artifact, _ = realize(agent, backend=backend, **how[backend]).execute("go")
    assert artifact == {"a": 1}


def _litellm_reply(text):
    return {"choices": [{"message": {"content": text}}]}


@pytest.mark.parametrize(
    "model, strategy, native",
    [
        ("sonnet", "auto", False),
        ("opus", "auto", False),
        ("openrouter:anthropic/claude-opus-5.6", "auto", False),
        ("haiku", "auto", True),
        ("openai:gpt-4o", "auto", True),
        ("anthropic:claude-opus-5", "auto", True),
        ("sonnet", "tool", True),
    ],
)
def test_langgraph_forces_no_tool_on_a_model_that_refuses_it(model, strategy, native):
    schema = {"type": "object", "properties": {}}
    agent = AgentDefinition(
        name="x",
        description="d",
        model=model,
        returns=ReturnContract(json_schema=schema),
    )
    made = RunnableLLMGraphAgent(agent, structured_strategy=strategy)
    assert (made.build_response_format() is not None) is native
    assert "JSON" in made.build_system_prompt()  # asked for in words either way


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
