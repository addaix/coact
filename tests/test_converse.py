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
    conversation_runtimes,
    check_payer,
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
    """One message stream, as the SDK has: each query queues its scripted messages, and
    ``receive_response`` reads the stream up to the next result, whoever queued it.
    ``tool_calls`` lists, per query, the host tools the 'session' calls (through the
    conversation, as the SDK would) when that query is answered."""

    def __init__(self, conv, scripts, tool_calls=()):
        self.conv, self.scripts, self.tool_calls = conv, list(scripts), list(tool_calls)
        self.queries, self.connected, self.interrupted = [], False, False
        self.tool_results, self.stream, self.due_calls = [], [], []

    async def connect(self):
        self.connected = True

    async def query(self, text):
        self.queries.append(text)
        self.stream.extend(self.scripts.pop(0))
        self.due_calls.extend(self.tool_calls.pop(0) if self.tool_calls else [])

    async def receive_response(self):
        while self.due_calls:
            name, args = self.due_calls.pop(0)
            self.tool_results.append(await self.conv._dispatch(name, args))
        while self.stream:
            message = self.stream.pop(0)
            await asyncio.sleep(0)
            yield message
            if type(message).__name__ == "ResultMessage":
                return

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
    assert "sdk" in conversation_runtimes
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
    assert holder["client"].tool_results[0] == {
        "content": [{"type": "text", "text": "shown"}]
    }
    failed = holder["client"].tool_results[1]
    assert failed["is_error"] and "the page went away" in failed["content"][0]["text"]


def test_no_call_outside_a_turn():
    conv, _ = make([[result()]])
    assert asyncio.run(conv._dispatch("board_show", {})) == {
        "content": [{"type": "text", "text": NO_TURN}],
        "is_error": True,
    }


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
    asyncio.run(conv.interrupt())  # no turn running: nothing to stop
    assert not holder["client"].interrupted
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
    )._option_kwargs()
    assert kw["tools"] == ["Bash", "Read", "Skill"]
    assert kw["allowed_tools"] == [
        "Read",
        "Bash(ol owed:*)",
        "Skill",
        "mcp__host__show",
    ]
    assert (
        kw["setting_sources"] == ["user", "project"] and kw["strict_mcp_config"] is True
    )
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
    )._option_kwargs()
    assert (
        kw["env"]["ANTHROPIC_API_KEY"] == "" and kw["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    )


def test_swapping_the_credential_provider():
    agent = AgentDefinition(name="a", description="d")
    default = SdkConversation(agent)._option_kwargs()["env"]
    brought = SdkConversation(
        agent, credentials=api_key(lambda: "sk-dummy-brought")
    )._option_kwargs()["env"]
    custom = SdkConversation(
        agent,
        credentials=lambda: {
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CONFIG_DIR": "/elsewhere",
        },
    )._option_kwargs()["env"]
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
        SdkConversation(AgentDefinition(name="a", description="d"))._build_options()


def test_bad_tool_name_and_bare_server_name():
    agent = AgentDefinition(name="a", description="d")
    with pytest.raises(ValueError, match="commandIdToToolName"):
        converse(agent, tools=[{"name": "board.show"}])
    with pytest.raises(ValueError, match="bare name"):
        SdkConversation(
            AgentDefinition(name="a", description="d", mcp_servers=["fleet"])
        )._agent_servers()


# --- behaviours from the review ------------------------------------------------


def test_skills_need_setting_sources_and_none_without():
    plain = SdkConversation(AgentDefinition(name="a", description="d"))._option_kwargs()
    assert plain["setting_sources"] == []
    chosen = SdkConversation(
        AgentDefinition(name="a", description="d", skills=["x"]),
        setting_sources=["project"],
    )._option_kwargs()
    assert chosen["setting_sources"] == ["project"]


def test_a_mapping_result_passes_through():
    async def call(name, args):
        return {"content": [{"type": "text", "text": "no"}], "is_error": True}

    conv, holder = make([[result()]], tool_calls=[[("board_show", {})]])
    asyncio.run(collect(conv, "q", call))
    assert holder["client"].tool_results[0]["is_error"] is True


def test_an_abandoned_turn_is_wound_down_before_the_next():
    first = [init(), start("m1"), delta("a"), delta("b"), result(session="s1")]
    conv, holder = make([first, [init(), start("m2"), delta("second"), result()]])

    async def go():
        turn = conv.turn("one", None)
        async for event in turn:
            if event["type"] == "text":
                break  # the page went away mid-turn
        await turn.aclose()
        return [e async for e in conv.turn("two", None)]

    events = asyncio.run(go())
    assert holder["client"].interrupted
    assert [e["text"] for e in events if e["type"] == "text"] == ["second"]


def test_a_turn_after_close_resumes_the_session():
    seen = []

    def factory(conv):
        seen.append(conv._option_kwargs().get("resume"))
        return FakeClient(conv, [[init("s7"), result("s7")]])

    agent = AgentDefinition(name="a", description="d")
    conv = converse(agent, client_factory=factory)
    asyncio.run(collect(conv, "one"))
    asyncio.run(conv.close())
    asyncio.run(collect(conv, "two"))
    assert seen == [None, "s7"]


def test_the_wrong_payer_stops_the_turn():
    def keyed():
        return _msg(
            "SystemMessage",
            subtype="init",
            data={"session_id": "s", "apiKeySource": "ANTHROPIC_API_KEY"},
        )

    conv, holder = make([[keyed(), result()]])
    with pytest.raises(PermissionError, match="rule out"):
        asyncio.run(collect(conv, "q"))
    assert conv._client is None
    assert check_payer(api_key(lambda: "k"), "ANTHROPIC_API_KEY") is None


@pytest.mark.parametrize("source", ["apiKeyHelper", "/login managed key"])
def test_a_key_from_the_settings_is_not_the_login(source):
    init_with_key = _msg(
        "SystemMessage",
        subtype="init",
        data={"session_id": "s", "apiKeySource": source},
    )
    conv, holder = make([[init_with_key, result()]])
    with pytest.raises(PermissionError, match="rule out"):
        asyncio.run(collect(conv, "q"))
    assert conv._client is None
    assert holder["client"].interrupted and not holder["client"].connected


def test_a_session_that_does_not_name_its_payer_stops_the_turn():
    silent = _msg("SystemMessage", subtype="init", data={"session_id": "s"})
    conv, _ = make([[silent, result()]])
    with pytest.raises(PermissionError, match="payer is unknown"):
        asyncio.run(collect(conv, "q"))
    assert check_payer(api_key(lambda: "k"), None)
    assert check_payer(lambda: {}, None) is None


def test_a_provider_may_still_refuse_one_source():
    def mine():
        return {}

    mine.refuses = "apiKeyHelper"
    assert check_payer(mine, "apiKeyHelper")
    assert check_payer(mine, "none") is None
    assert check_payer(plan_login, "oauth") is None


def test_sdk_options_cannot_replace_env_or_servers():
    agent = AgentDefinition(name="a", description="d")
    for key in ("env", "mcp_servers"):
        with pytest.raises(ValueError, match="sdk_options may not set"):
            SdkConversation(agent, sdk_options={key: {}})


def test_a_subagents_use_of_a_host_tool_is_reported():
    conv, _ = make(
        [
            [
                assistant(
                    "x",
                    text("inner"),
                    tool_use("t2", "mcp__host__board_show"),
                    parent="t1",
                ),
                result(),
            ]
        ]
    )
    events = asyncio.run(collect(conv, "q"))
    assert [e["type"] for e in events] == ["tool_use", "turn_end"]
    assert events[0]["tool"] == "board_show"


def test_server_name_clash():
    agent = AgentDefinition(
        name="a",
        description="d",
        mcp_servers=[{"name": "host", "type": "stdio", "command": "x"}],
    )
    with pytest.raises(ValueError, match="server_name"):
        SdkConversation(agent, tools=[{"name": "show"}])


def rate_limit(used=0.42, window="seven_day"):
    info = _msg(
        "RateLimitInfo",
        status="allowed",
        rate_limit_type=window,
        utilization=None,
        resets_at=1797292800,
        raw={
            "unifiedWindows": {
                window: {"utilization": used, "resetsAt": 1797292800, "status": "allowed"}
            }
        },
    )
    return _msg("RateLimitEvent", rate_limit_info=info, uuid="u", session_id="s1")


def test_the_plan_usage_is_reported_as_a_rate_limit_event():
    conv, _ = make([[init(), start("m1"), delta("Hi"), rate_limit(), result()]])
    events = asyncio.run(collect(conv, "hi"))
    assert [e["type"] for e in events] == ["session", "text", "rate_limit", "turn_end"]
    limit = events[2]
    assert (limit["window"], limit["used"], limit["resets_at"]) == ("seven_day", 0.42, 1797292800)
    assert limit["windows"] == {
        "seven_day": {"used": 0.42, "resets_at": 1797292800, "status": "allowed"}
    }


# --- the payer, before the first question ---------------------------------------

#: A login that ``claude`` saved, and one given as a token (or beside a key).
LOGIN = {"subscriptionType": "Claude Max", "apiProvider": "firstParty"}
TOKEN = {"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN", "apiProvider": "firstParty"}
KEY = {
    "tokenSource": "none",
    "apiKeySource": "ANTHROPIC_API_KEY",
    "apiProvider": "firstParty",
}


def make_with_account(account, scripts, **kwargs):
    """A conversation whose session reports ``account`` when it opens."""
    conv, holder = make(scripts, **kwargs)
    plain = conv.client_factory

    def factory(conv):
        client = plain(conv)

        async def get_server_info():
            assert client.connected
            return {"commands": [], "account": account}

        client.get_server_info = get_server_info
        return client

    conv.client_factory = factory
    return conv, holder


@pytest.mark.parametrize(
    "account, said",
    [
        (KEY, "ANTHROPIC_API_KEY"),
        ({**LOGIN, "apiKeySource": "apiKeyHelper"}, "apiKeyHelper"),
        ({"apiProvider": "bedrock"}, "bedrock"),
        ({**LOGIN, "tokenSource": "ANTHROPIC_AUTH_TOKEN"}, "ANTHROPIC_AUTH_TOKEN"),
    ],
)
def test_the_wrong_payer_is_found_before_the_question_is_sent(account, said):
    conv, holder = make_with_account(account, [[init(), result()]])
    with pytest.raises(PermissionError, match=f"{said}.*rule out"):
        asyncio.run(collect(conv, "q"))
    client = holder["client"]
    assert client.queries == [] and not client.connected
    assert conv._client is None


@pytest.mark.parametrize(
    "account, said",
    [
        (LOGIN, "not ANTHROPIC_API_KEY"),
        (TOKEN, "not ANTHROPIC_API_KEY"),
        ({"tokenSource": "claude.ai"}, "not ANTHROPIC_API_KEY"),
        ({"apiProvider": "bedrock"}, "bedrock"),
    ],
)
def test_a_key_that_is_not_used_is_found_before_the_question_is_sent(account, said):
    credentials = api_key(lambda: "k")
    conv, holder = make_with_account(account, [[]], credentials=credentials)
    with pytest.raises(PermissionError, match=said):
        asyncio.run(collect(conv, "q"))
    assert holder["client"].queries == []


@pytest.mark.parametrize("account", [KEY, {}])
def test_a_key_that_is_used_or_an_account_that_says_nothing_goes_on(account):
    keyed = _msg(
        "SystemMessage",
        subtype="init",
        data={"session_id": "s", "apiKeySource": "ANTHROPIC_API_KEY"},
    )
    conv, _ = make_with_account(
        account, [[keyed, result()]], credentials=api_key(lambda: "k")
    )
    assert asyncio.run(collect(conv, "q"))[-1]["type"] == "turn_end"


@pytest.mark.parametrize(
    "account", [LOGIN, TOKEN, {}, None, {"email": "a@example.org"}]
)
def test_the_right_payer_or_an_account_that_says_nothing_goes_on(account):
    conv, holder = make_with_account(account, [[init(), result()], [init(), result()]])

    async def twice():
        return [await collect(conv, "one"), await collect(conv, "two")]

    for events in asyncio.run(twice()):
        assert events[-1]["type"] == "turn_end"
    assert holder["client"].queries == ["one", "two"]


def test_the_first_message_is_still_checked():
    keyed = _msg(
        "SystemMessage",
        subtype="init",
        data={"session_id": "s", "apiKeySource": "ANTHROPIC_API_KEY"},
    )
    conv, _ = make_with_account(LOGIN, [[keyed, result()]])
    with pytest.raises(PermissionError, match="rule out"):
        asyncio.run(collect(conv, "q"))


def test_credentials_that_name_no_provider_may_take_any_route():
    """A host's own provider for Bedrock or a gateway keeps working."""

    def mine():
        return {}

    mine.accepts = ("none",)
    for account in (
        {"apiProvider": "bedrock"},
        {**LOGIN, "tokenSource": "ANTHROPIC_AUTH_TOKEN"},
    ):
        conv, _ = make_with_account(account, [[init(), result()]], credentials=mine)
        assert asyncio.run(collect(conv, "q"))[-1]["type"] == "turn_end"
