"""Lists of tools and skills written as text in an agent file or a ``coact:`` block."""

import pytest

from coact import (
    AgentDefinition,
    from_claude_agent_md,
    parse_coact_meta,
    to_claude_agent_md,
)
from coact.complete import complete
from coact.util import as_name_list


def _md(*lines):
    return "\n".join(
        ["---", "name: a", "description: d", *lines, "---", "Be brief.", ""]
    )


def test_text_reads_as_the_same_list():
    as_text = from_claude_agent_md(
        _md(
            "tools: Read, Bash(git log:*, git diff:*), Grep",
            "disallowedTools: Write,Edit",
            "skills: notes, board",
            "mcpServers: github",
        )
    )
    assert as_text.tools == ["Read", "Bash(git log:*, git diff:*)", "Grep"]
    assert as_text.disallowed_tools == ["Write", "Edit"]
    assert as_text.skills == ["notes", "board"]
    assert as_text.mcp_servers == ["github"]
    assert from_claude_agent_md(to_claude_agent_md(as_text)) == as_text


@pytest.mark.parametrize(
    "line, tools",
    [("model: haiku", None), ("tools: []", []), ("tools: ''", [])],
)
def test_absent_and_empty_stay_different(line, tools):
    assert from_claude_agent_md(_md(line)).tools == tools


def test_a_coact_block_reads_text_too(tmp_path):
    text = _md(
        "coact:", "  tools: Read, Grep", "  disallowed_tools: Bash", "  skills: board"
    )
    meta = parse_coact_meta(text)
    assert (meta.tools, meta.disallowed_tools) == (["Read", "Grep"], ["Bash"])
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "SKILL.md").write_text(text)
    agent = complete(folder)
    assert isinstance(agent, AgentDefinition)
    assert agent.tools == ["Read", "Grep"] and agent.skills == ["a", "board"]


def test_lists_and_mappings_are_kept_as_given():
    servers = [{"name": "x", "type": "stdio"}, "github"]
    assert as_name_list(servers) is servers
    assert as_name_list("Bash(git") == ["Bash(git"]
    assert as_name_list(" , ") == []
