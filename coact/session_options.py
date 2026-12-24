"""What a session of an agent definition may do, stated as Agent SDK options.

``allowed_tools`` alone pre-approves tools; it neither removes the others nor says
which of the user's settings apply. :func:`session_limits` states the rest, and both
ways of running a definition use it (:func:`coact.realize` with ``backend='sdk'`` and
:func:`coact.converse`). They differ in two things: a task uses the definition's own
``permission_mode`` when it has one, a conversation the one its host gives; and ``*`` names
every built-in tool for a task, none for a conversation.

A definition that names skills loads the user's and the project's settings, where its
skills are found, so permission rules written there apply too: a user's own rule for
``Bash`` covers more than a definition's ``Bash(git log:*)``. One that names none loads
no settings, so what a user's own rules deny is not denied there.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from coact.base import AgentDefinition

#: How an agent file names every tool.
ALL_TOOLS = "*"
#: The tool through which a session opens a skill.
SKILL_TOOL = "Skill"


def builtin_tools(rules: Iterable[str]) -> list[str]:
    """The built-in tools a list of permission rules names (MCP tools are not built in).

    >>> builtin_tools(['Read', 'Bash(git log:*)', 'Bash(git diff:*)', 'mcp__host__show'])
    ['Bash', 'Read']
    """
    return sorted({r.split("(", 1)[0] for r in rules if not r.startswith("mcp__")})


def default_setting_sources(agent: AgentDefinition) -> list[str]:
    """The settings a session loads: none, or the user's and the project's when the
    definition names skills, which are found there."""
    return ["user", "project"] if agent.skills else []


def session_limits(
    agent: AgentDefinition,
    rules: Iterable[str],
    *,
    setting_sources: Iterable[str] | None = None,
    disable_hooks: bool = True,
    permission_mode: str = "dontAsk",
) -> dict[str, Any]:
    """The ``ClaudeAgentOptions`` fields that bound a session of ``agent``.

    ``rules`` are the tool rules the session is given: only the built-in tools they name
    exist in it (plus ``Skill`` when the definition names skills).

    >>> ad = AgentDefinition(name='a', description='d', skills=['notes'])
    >>> limits = session_limits(ad, ['Read', 'Bash(git log:*)'])
    >>> limits['tools'], limits['skills'], limits['setting_sources']
    (['Bash', 'Read', 'Skill'], ['notes'], ['user', 'project'])
    >>> limits['strict_mcp_config'], limits['permission_mode'], limits['settings']
    (True, 'dontAsk', '{"disableAllHooks": true}')
    """
    if setting_sources is None:
        setting_sources = default_setting_sources(agent)
    limits: dict[str, Any] = {
        "tools": builtin_tools([*rules, *([SKILL_TOOL] if agent.skills else [])]),
        "skills": list(agent.skills),
        "setting_sources": list(setting_sources),
        "strict_mcp_config": True,
        "permission_mode": permission_mode,
    }
    if disable_hooks:
        limits["settings"] = json.dumps({"disableAllHooks": True})
    return limits


def require_options(
    options_class: type, kwargs: Mapping[str, Any], *, needed_by: str
) -> None:
    """Raise when the installed SDK does not know one of the options in ``kwargs``.

    Leaving out one that bounds the session would widen what it may do without a word.
    """
    known = {f.name for f in dataclasses.fields(options_class)}
    unknown = sorted(set(kwargs) - known)
    if unknown:
        raise RuntimeError(
            f"the installed claude-agent-sdk has no option(s) {unknown}: upgrade "
            f"it ({needed_by} needs e.g. >=0.2.189)"
        )
