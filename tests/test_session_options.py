"""Both ways of running a definition give it the same limits."""

import importlib.util

import pytest

from coact import AgentDefinition, ReturnContract, realize
from coact.converse import SdkConversation
from coact.session_options import require_options, session_limits

_HAS_SDK = importlib.util.find_spec("claude_agent_sdk") is not None
needs_sdk = pytest.mark.skipif(not _HAS_SDK, reason="claude_agent_sdk not installed")

LIMITS = (
    "tools",
    "skills",
    "setting_sources",
    "strict_mcp_config",
    "permission_mode",
    "settings",
)


def _agent(**kw):
    return AgentDefinition(name="a", description="d", prompt="Be brief.", **kw)


def _options(agent, **kw):
    return realize(agent, backend="sdk", **kw).build_options()


@needs_sdk
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"tools": []},
        {"tools": ["Read", "Bash(git log:*)", "mcp__board__show"]},
        {"tools": ["Read"], "skills": ["notes"]},
    ],
)
def test_one_task_and_a_conversation_have_the_same_limits(fields):
    task = _options(_agent(**fields))
    talk = SdkConversation(_agent(**fields))._option_kwargs()
    assert {k: getattr(task, k) for k in LIMITS} == {k: talk[k] for k in LIMITS}


@needs_sdk
def test_a_read_only_definition_has_only_its_tools():
    opts = _options(_agent(tools=["Read", "Grep"]))
    assert opts.tools == ["Grep", "Read"] and opts.allowed_tools == ["Read", "Grep"]
    assert opts.setting_sources == [] and opts.skills == []
    assert opts.permission_mode == "dontAsk" and opts.strict_mcp_config is True


@needs_sdk
def test_no_tools_and_unstated_tools_stay_different():
    assert _options(_agent(tools=[])).tools == []
    assert _options(_agent()).tools == ["Glob", "Grep", "Read"]


@needs_sdk
def test_the_named_skill_is_handed_over():
    opts = _options(_agent(tools=["Read"], skills=["notes"]))
    assert opts.skills == ["notes"] and "Skill" in opts.tools
    assert opts.setting_sources == ["user", "project"]


@needs_sdk
def test_the_definition_s_own_permission_mode_wins():
    assert _options(_agent(permission_mode="plan")).permission_mode == "plan"


@needs_sdk
def test_the_return_tool_is_still_reachable():
    contract = ReturnContract(json_schema={"type": "object", "properties": {}})
    opts = _options(_agent(tools=["Read"], returns=contract), return_mode="tool")
    assert opts.tools == ["Read"]
    assert [t for t in opts.allowed_tools if t.startswith("mcp__")]
    assert opts.mcp_servers


def test_an_sdk_without_one_of_the_limits_is_refused():
    import dataclasses

    older = dataclasses.make_dataclass("Options", ["allowed_tools", "tools"])
    limits = session_limits(_agent(), ["Read"])
    with pytest.raises(RuntimeError, match="setting_sources.*upgrade"):
        require_options(older, limits, needed_by="this")


def test_hooks_stay_on_only_when_asked():
    assert "settings" not in session_limits(_agent(), [], disable_hooks=False)


@needs_sdk
def test_every_tool_is_named_by_a_star():
    opts = _options(_agent(tools=["*"]))
    assert opts.tools == {"type": "preset", "preset": "claude_code"}
    assert opts.allowed_tools == ["*"]
