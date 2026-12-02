"""Tests for coact.converse: the conversation contract, without a live session.

A fake client stands in for ``ClaudeSDKClient`` (``client_factory=``); its messages are
plain objects whose class names match the SDK's, which is all the event mapping reads.
"""

import asyncio
import dataclasses
import sys
import types

import pytest

from coact import AgentDefinition
from coact.converse import (
    NO_TURN,
    Conversation,
    SdkConversation,
    api_key,
    converse,
    conversers,
    plan_login,
)


# --- fakes named like the SDK's message classes ------------------------------


def _msg(kind, **fields):
    return type(kind, (), {})() if not fields else _obj(kind, fields)


def _obj(kind, fields):
    obj = type(kind, (), {})()
    obj.__dict__.update(fields)
    return obj


def init(session="s1"):
    return _msg(
        "SystemMessage",
        subtype="init",
        data={
            "session_id": session,
            "model": "m",
            "apiKeySource": "none",
            "tools": ["Read"],
        },
    )


def start(mid):
    return _msg("StreamEvent", event={"type": "message_start", "message": {"id": mid}})


def delta(text):
    return _msg(
        "StreamEvent",
        event={
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": text},
        },
    )


def assistant(mid, *blocks, parent=None):
    return _msg(
        "AssistantMessage",
        message_id=mid,
        content=list(blocks),
        parent_tool_use_id=parent,
    )


def text(t):
    return _msg("TextBlock", text=t)


def tool_use(tid, name, inp=None):
    return _msg("ToolUseBlock", id=tid, name=name, input=inp or {})


def tool_result(tid, is_error=False):
    return _msg(
        "UserMessage",
        content=[_msg("ToolResultBlock", tool_use_id=tid, is_error=is_error)],
    )


def result(session="s1", is_error=False):
    return _msg(
        "ResultMessage",
        session_id=session,
        duration_ms=10,
        num_turns=1,
        stop_reason="end_turn",
        usage={"in": 1},
        total_cost_usd=0.01,
        is_error=is_error,
        result="boom" if is_error else "ok",
    )


class FakeClient:
    """Plays one scripted list of messages per query. ``tool_calls`` lists, per query,
    the host tools the 'session' calls (through the conversation, as the SDK would)."""

    def __init__(self, conv, scripts, tool_calls=()):
        self.conv, self.scripts, self.tool_calls = conv, list(scripts), list(tool_calls)
        self.queries, self.connected, self.interrupted = [], False, False
        self.tool_results = []

    async def connect(self):
        self.connected = True

    async def query(self, text):
        self.queries.append(text)

    async def receive_response(self):
        calls = self.tool_calls.pop(0) if self.tool_calls else []
        for name, args in calls:
            self.tool_results.append(await self.conv.dispatch(name, args))
        for message in self.scripts.pop(0):
            await asyncio.sleep(0)
            yield message

    async def interrupt(self):
        self.interrupted = True

    async def disconnect(self):
        self.connected = False


def make(scripts, tool_calls=(), **kwargs):
    agent = AgentDefinition(name="helper", description="Helps.", prompt="Be brief.")
    holder = {}

    def factory(conv):
        holder["client"] = FakeClient(conv, scripts, tool_calls)
        return holder["client"]

    conv = converse(
        agent,
        tools=[{"name": "board_show", "description": "Show cards."}],
        client_factory=factory,
        **kwargs,
    )
    return conv, holder


async def collect(conv, said, call=None):
    async def default(name, args):
        return f"ran {name}"

    return [e async for e in conv.turn(said, call or default)]


# --- the contract -------------------------------------------------------------


def test_registry_and_protocol():
    conv, _ = make([[]])
    assert "sdk" in conversers
    assert isinstance(conv, Conversation)


def test_a_streamed_turn():
    conv, holder = make(
        [
            [
                init(),
                start("m1"),
                delta("Hel"),
                delta("lo"),
                assistant("m1", text("Hello")),
                result(),
            ]
        ]
    )
    events = asyncio.run(collect(conv, "hi"))
    assert [e["type"] for e in events] == ["session", "text", "text", "turn_end"]
    assert (
        "".join(e["text"] for e in events if e["type"] == "text") == "Hello"
    )  # not sent twice
    assert events[-1]["cost_usd"] == 0.01 and events[-1]["is_error"] is False
    assert conv.session_id == "s1" and holder["client"].queries == ["hi"]


def test_text_after_a_tool_result_without_deltas_comes_whole():
    script = [
        init(),
        start("m1"),
        delta("Looking."),
        assistant(
            "m1",
            text("Looking."),
            tool_use("t1", "mcp__host__board_show", {"items": ["a"]}),
        ),
        tool_result("t1"),
        start("m2"),
        assistant("m2", text("Done: one card.")),
        result(),
    ]
    conv, _ = make([script])
    events = asyncio.run(collect(conv, "show"))
    texts = [(e["text"], e["delta"]) for e in events if e["type"] == "text"]
    assert texts == [("Looking.", True), ("Done: one card.", False)]
    use = next(e for e in events if e["type"] == "tool_use")
    assert (
        use["host"] is True
        and use["tool"] == "board_show"
        and use["input"] == {"items": ["a"]}
    )
    assert {"type": "tool_result", "id": "t1", "is_error": False} in events


def test_subagent_messages_are_left_out():
    conv, _ = make(
        [
            [
                assistant("x", text("inner"), parent="t9"),
                assistant("m1", text("outer")),
                result(),
            ]
        ]
    )
    events = asyncio.run(collect(conv, "q"))
    assert [e["text"] for e in events if e["type"] == "text"] == ["outer"]


def test_call_arrives_per_turn_and_failures_become_results():
    seen = []

    async def first(name, args):
        seen.append(("first", name, args))
        return "shown"

    async def second(name, args):
        raise RuntimeError("the page went away")

    conv, holder = make(
        [[result()], [result()]],
        tool_calls=[[("board_show", {"items": [1]})], [("board_show", {})]],
    )
    asyncio.run(collect(conv, "one", first))
    asyncio.run(collect(conv, "two", second))
    assert seen == [("first", "board_show", {"items": [1]})]
    assert holder["client"].tool_results[0] == ("shown", False)
    text, failed = holder["client"].tool_results[1]
    assert failed and "the page went away" in text


def test_no_call_outside_a_turn():
    conv, _ = make([[result()]])
    assert asyncio.run(conv.dispatch("board_show", {})) == (NO_TURN, True)


def test_turns_do_not_overlap():
    conv, holder = make([[delta("a"), result()], [delta("b"), result()]])

    async def both():
        order = []

        async def run(said):
            async for e in conv.turn(said, None):
                order.append((said, e["type"]))

        await asyncio.gather(run("one"), run("two"))
        return order

    order = asyncio.run(both())
    assert [s for s, _ in order] == ["one", "one", "two", "two"]


def test_error_turn_and_close():
    conv, holder = make([[result(is_error=True)]])
    events = asyncio.run(collect(conv, "q"))
    assert events[-1]["is_error"] and events[-1]["error"] == "boom"
    asyncio.run(conv.interrupt())
    assert holder["client"].interrupted
    asyncio.run(conv.close())
    assert not holder["client"].connected and conv._client is None


# --- options and the credential seam -----------------------------------------


def test_options_state_what_the_session_may_use():
    agent = AgentDefinition(
        name="a",
        description="d",
        prompt="P",
        tools=["Read", "Bash(ol owed:*)"],
        skills=["openloops"],
        model="sonnet",
    )
    kw = SdkConversation(
        agent, tools=[{"name": "show"}], effort="low", preset="claude_code"
    ).option_kwargs()
    assert kw["tools"] == ["Bash", "Read", "Skill"]
    assert kw["allowed_tools"] == [
        "Read",
        "Bash(ol owed:*)",
        "Skill",
        "mcp__host__show",
    ]
    assert kw["setting_sources"] == [] and kw["strict_mcp_config"] is True
    assert (
        kw["permission_mode"] == "dontAsk"
        and '"disableAllHooks": true' in kw["settings"]
    )
    assert kw["system_prompt"] == {
        "type": "preset",
        "preset": "claude_code",
        "append": "P",
    }
    assert kw["model"] == "sonnet" and kw["effort"] == "low"


def test_plan_login_blanks_a_key_from_the_hosts_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-host-dummy")
    kw = SdkConversation(
        AgentDefinition(name="a", description="d"),
        env={"ANTHROPIC_API_KEY": "sk-dummy"},
    ).option_kwargs()
    assert (
        kw["env"]["ANTHROPIC_API_KEY"] == "" and kw["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    )


def test_swapping_the_credential_provider():
    agent = AgentDefinition(name="a", description="d")
    default = SdkConversation(agent).option_kwargs()["env"]
    brought = SdkConversation(
        agent, credentials=api_key(lambda: "sk-dummy-brought")
    ).option_kwargs()["env"]
    custom = SdkConversation(
        agent,
        credentials=lambda: {
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CONFIG_DIR": "/elsewhere",
        },
    ).option_kwargs()["env"]
    assert default["ANTHROPIC_API_KEY"] == "" == plan_login()["ANTHROPIC_API_KEY"]
    assert brought["ANTHROPIC_API_KEY"] == "sk-dummy-brought"
    assert custom["CLAUDE_CONFIG_DIR"] == "/elsewhere"


def test_api_key_from_env_is_read_when_the_session_starts(monkeypatch):
    provider = api_key("COACT_TEST_KEY")
    monkeypatch.setenv("COACT_TEST_KEY", "sk-dummy-env")
    assert provider()["ANTHROPIC_API_KEY"] == "sk-dummy-env"
    monkeypatch.delenv("COACT_TEST_KEY")
    with pytest.raises(LookupError):
        provider()


def test_an_option_the_sdk_lacks_is_an_error(monkeypatch):
    @dataclasses.dataclass
    class OldOptions:  # an SDK release that predates skills= and effort=
        system_prompt: object = None
        allowed_tools: object = None

    fake = types.ModuleType("claude_agent_sdk")
    fake.ClaudeAgentOptions = OldOptions
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake)
    with pytest.raises(RuntimeError, match="upgrade"):
        SdkConversation(AgentDefinition(name="a", description="d")).build_options()


def test_bad_tool_name_and_bare_server_name():
    agent = AgentDefinition(name="a", description="d")
    with pytest.raises(ValueError, match="commandIdToToolName"):
        converse(agent, tools=[{"name": "board.show"}])
    with pytest.raises(ValueError, match="bare name"):
        SdkConversation(
            AgentDefinition(name="a", description="d", mcp_servers=["fleet"])
        )._agent_servers()
