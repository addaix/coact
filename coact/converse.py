"""CONVERSE — run an agent definition as a live conversation.

:func:`coact.realize` runs a definition as **one task**: a prompt goes in, the session
runs to completion, an artefact comes back. A host that holds a conversation (a chat
panel, a voice loop, a page assistant) needs the same definition run another way: many
turns on one session, tools of the host's own, and what happens reported as it happens::

    conversation = converse(agent, tools=[...])      # tools: name, description, input schema
    async for event in conversation.turn("what changed since yesterday?", call):
        ...                                          # plain dicts, ready for a wire
    await conversation.close()

**The contract** (:class:`Conversation`) is small on purpose, so that runtimes other than
the Agent SDK can stand behind it (an interactive session reached through a Claude Code
channel is the one it was checked against):

- ``turn(text, call)`` yields events for one turn and ends when the turn ends. ``call`` is
  the host's ``async (name, args) -> str``: a host tool's body calls it. It arrives with
  each turn, not at construction, so the host can apply rules of its own per turn (refuse
  an acting tool after the session read untrusted text, ask a person, send the call to
  another process). Turns never overlap: a second ``turn`` waits for the first.
- ``interrupt()`` stops the running turn; ``close()`` ends the conversation.
- ``session_id`` is the session's id once the first turn started (``None`` before).

**Events** are JSON-ready dicts with a ``type`` (see :data:`EVENT_TYPES`). Only ``text``
and ``turn_end`` are guaranteed; the rest are reported when the runtime can see them:

- ``session``: at the start of a turn, what is answering (``session_id``, ``model``, ``claude_version``,
  ``key_source``, ``tools``, ``cwd``).
- ``text``: text as it is written (``delta: True``), or one whole piece (``delta: False``)
  when the runtime has no deltas for it.
- ``tool_use``: a tool the session called (``id``, ``name``, ``input``; for a host tool,
  ``host: True`` and ``tool``, the host's own name).
- ``tool_result``: that call's result came back (``id``, ``is_error``).
- ``turn_end``: the turn ended (``session_id``, ``duration_ms``, ``num_turns``,
  ``stop_reason``, ``is_error``, ``error``; ``usage`` and ``cost_usd`` are ``None`` when
  the runtime does not report them).

What a subagent of the session says or does is not part of the turn's events.

**Seams** (keyword arguments of :func:`converse`):

- ``runtime=``: what runs the session. Default ``"sdk"``, the Claude Agent SDK's
  conversation client; register another in :data:`conversers` (open-closed).
- ``credentials=``: where the session's credential comes from, as a function that returns
  the environment entries to lay over the child's (:data:`Credentials`). Default
  :func:`plan_login`: blank any API key so the login already on the machine answers.
  Replacement: :func:`api_key`, a key the user brings. coact never reads a login.
- ``client_factory=`` (sdk runtime): how the SDK client is made; tests inject a fake.

What a conversation takes from the user's own setup is stated, not inherited: no setting
sources, no hooks, only the servers named, ``permission_mode='dontAsk'`` (nothing can be
answered at a terminal, so whatever is not allowed is refused), unless the host says
otherwise. The return contract of a definition has no meaning in a conversation and is
not wired. By default the ``claude`` program is the one the installed SDK release ships
(``cli_path=None``): each release is tested against its own, and an older SDK cannot
parse messages a newer ``claude`` emits.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional, Protocol, Union, runtime_checkable

from skill.registry import Registry

from coact.base import AgentDefinition
from coact.policy import CompletionPolicy
from coact.util import check_requirements

#: The host's tool-calling function: ``await call(name, args)`` returns the tool's text.
ToolCall = Callable[[str, Mapping], Awaitable[str]]
#: A credential provider: returns environment entries laid over the session's environment.
Credentials = Callable[[], Mapping[str, str]]

#: Every event type a runtime may yield. ``text`` and ``turn_end`` are always produced.
EVENT_TYPES = ("session", "text", "tool_use", "tool_result", "turn_end")

#: Registry of conversation runtimes (``converse(agent, runtime=<name>)``).
conversers: Registry[Callable] = Registry("conversation_runtimes")

#: Names a model's API accepts for a tool (what acture's ``commandIdToToolName`` produces).
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Built-in tools a definition with ``tools=None`` gets: read-only, as ``realize_sdk``.
DFLT_BUILTINS = ("Read", "Grep", "Glob")
#: What a tool body returns when the host's ``call`` is used outside a turn.
NO_TURN = "Refused: no turn is running."


# ---------------------------------------------------------------------------
# The contract
# ---------------------------------------------------------------------------


@runtime_checkable
class Conversation(Protocol):
    """A live conversation with one agent session (see the module docstring)."""

    session_id: Optional[str]

    def turn(self, text: str, call: ToolCall) -> AsyncIterator[dict]: ...

    async def interrupt(self) -> None: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class HostTool:
    """A tool the host hands the session: its body is the host's ``call``.

    >>> HostTool.coerce({'name': 'board_show', 'description': 'Show cards.'}).input_schema
    {'type': 'object', 'properties': {}}
    >>> HostTool.coerce({'name': 'board.show'})
    Traceback (most recent call last):
    ...
    ValueError: tool name 'board.show' is not one a model accepts (letters, digits, '_' and '-', at most 64): map it first, e.g. with acture's commandIdToToolName
    """

    name: str
    description: str = ""
    input_schema: Mapping = dataclasses.field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )

    @classmethod
    def coerce(cls, spec: Union["HostTool", Mapping]) -> "HostTool":
        """From a ``HostTool`` or an MCP-style dict (``inputSchema`` or ``input_schema``)."""
        if isinstance(spec, HostTool):
            tool = spec
        else:
            schema = spec.get("inputSchema") or spec.get("input_schema")
            tool = cls(
                name=spec["name"],
                description=spec.get("description") or "",
                **({"input_schema": dict(schema)} if schema else {}),
            )
        if not _TOOL_NAME.match(tool.name):
            raise ValueError(
                f"tool name {tool.name!r} is not one a model accepts (letters, digits, "
                "'_' and '-', at most 64): map it first, e.g. with acture's "
                "commandIdToToolName"
            )
        return tool


def converse(
    agent: Any,
    *,
    tools: Iterable[Union[HostTool, Mapping]] = (),
    runtime: str = "sdk",
    policy: Optional[CompletionPolicy] = None,
    **kwargs,
) -> Conversation:
    """Open a conversation with ``agent`` (a definition, an agent ``.md``, or a skill).

    Nothing starts until the first turn. ``kwargs`` go to the runtime.

    >>> ad = AgentDefinition(name='helper', description='Helps.', prompt='Be brief.')
    >>> conv = converse(ad, tools=[{'name': 'board_show', 'description': 'Show cards.'}])
    >>> conv.session_id is None, [t.name for t in conv.tools]
    (True, ['board_show'])
    >>> converse(ad, runtime='nope')
    Traceback (most recent call last):
    ...
    ValueError: Unknown conversation runtime: 'nope'. Available: sdk
    """
    from coact.realize import (
        coerce_agents,
    )  # realize imports a lot; keep converse light

    impl = conversers.get(runtime)
    if impl is None:
        available = ", ".join(sorted(conversers))
        raise ValueError(
            f"Unknown conversation runtime: {runtime!r}. Available: {available}"
        )
    agents = coerce_agents(agent, policy=policy)
    if len(agents) != 1:
        raise ValueError(f"a conversation has exactly one agent; got {len(agents)}")
    return impl(agents[0], tools=[HostTool.coerce(t) for t in tools], **kwargs)


# ---------------------------------------------------------------------------
# Credentials: the seam for what pays for a turn
# ---------------------------------------------------------------------------

#: The variables that would make ``claude`` bill an API key instead of the login.
API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def plan_login() -> dict[str, str]:
    """The default: the login already on the machine answers (its plan pays).

    Blanks any API key the host's environment holds, because ``claude`` prefers a key to
    the login. It reads nothing: the login stays where ``claude`` keeps it.

    >>> plan_login()
    {'ANTHROPIC_API_KEY': '', 'ANTHROPIC_AUTH_TOKEN': ''}
    """
    return dict.fromkeys(API_KEY_VARS, "")


def api_key(source: Union[str, Callable[[], str]] = "ANTHROPIC_API_KEY") -> Credentials:
    """A credential provider for a key the user brings (their API account pays).

    ``source`` is the name of an environment variable holding the key, or a function
    that returns it (a byok store, a secrets manager). The key is read when a session
    starts, never earlier, and is handed only to that session's environment.

    >>> provider = api_key(lambda: 'sk-test')
    >>> provider()
    {'ANTHROPIC_API_KEY': 'sk-test', 'ANTHROPIC_AUTH_TOKEN': ''}
    >>> api_key('COACT_NO_SUCH_VAR')()
    Traceback (most recent call last):
    ...
    LookupError: no API key: the environment variable COACT_NO_SUCH_VAR is empty or unset
    """

    def provide() -> dict[str, str]:
        if callable(source):
            key, where = source(), "the key source"
        else:
            key, where = (
                os.environ.get(source, ""),
                f"the environment variable {source}",
            )
        if not key:
            raise LookupError(f"no API key: {where} is empty or unset")
        return {"ANTHROPIC_API_KEY": key, "ANTHROPIC_AUTH_TOKEN": ""}

    return provide


# ---------------------------------------------------------------------------
# The sdk runtime
# ---------------------------------------------------------------------------


def _short(value: Any, limit: int = 2000) -> Any:
    """Keep an event small enough for a wire: a long input becomes truncated JSON text.

    >>> _short({'a': 1}), _short('x' * 10, limit=5)
    ({'a': 1}, '"xxx…')
    """
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class _TurnState:
    """What one turn has streamed: the message being streamed, and the ids of the
    messages whose text arrived as deltas (so their whole text is not sent again)."""

    current: Optional[str] = None
    streamed: set = dataclasses.field(default_factory=set)


class SdkConversation:
    """A conversation on the Claude Agent SDK's conversation client (``ClaudeSDKClient``).

    Host tools become one in-process MCP server (``server_name``), so their full names
    are ``mcp__<server_name>__<name>``. Every option the session would otherwise take from
    the user's own settings is stated here; ``sdk_options`` passes any other
    ``ClaudeAgentOptions`` field through, checked against the installed SDK.
    """

    def __init__(
        self,
        agent: AgentDefinition,
        *,
        tools: Iterable[Union[HostTool, Mapping]] = (),
        credentials: Credentials = plan_login,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
        preset: Optional[str] = None,
        effort: Optional[str] = None,
        setting_sources: Iterable[str] = (),
        disable_hooks: bool = True,
        permission_mode: str = "dontAsk",
        cli_path: Optional[str] = None,
        max_turns: Optional[int] = None,
        max_budget_usd: Optional[float] = None,
        resume: Optional[str] = None,
        server_name: str = "host",
        include_partial_messages: bool = True,
        sdk_options: Optional[Mapping[str, Any]] = None,
        client_factory: Optional[Callable[["SdkConversation"], Any]] = None,
    ):
        self.agent = agent
        self.tools = [HostTool.coerce(t) for t in tools]
        self.credentials = credentials
        self.env = dict(env or {})
        self.cwd, self.preset, self.effort = cwd, preset, effort
        self.setting_sources = list(setting_sources)
        self.disable_hooks, self.permission_mode = disable_hooks, permission_mode
        self.cli_path, self.max_turns = cli_path, max_turns
        self.max_budget_usd, self.resume = max_budget_usd, resume
        self.server_name = server_name
        self.include_partial_messages = include_partial_messages
        self.sdk_options = dict(sdk_options or {})
        self.client_factory = client_factory
        self.session_id: Optional[str] = resume
        self._client: Any = None
        self._call: Optional[ToolCall] = None
        self._lock = asyncio.Lock()
        self._by_full = {self.full_name(t.name): t.name for t in self.tools}

    def full_name(self, name: str) -> str:
        """The name the session knows a host tool by.

        >>> SdkConversation(AgentDefinition(name='a', description='d')).full_name('x')
        'mcp__host__x'
        """
        return f"mcp__{self.server_name}__{name}"

    # -- options -----------------------------------------------------------

    def option_kwargs(self) -> dict[str, Any]:
        """The ``ClaudeAgentOptions`` fields, before the host tools' server is built.

        >>> ad = AgentDefinition(name='a', description='d', prompt='Be brief.',
        ...                      tools=['Read', 'Bash(git log:*)'], skills=['notes'])
        >>> kw = SdkConversation(ad, tools=[{'name': 'show'}]).option_kwargs()
        >>> kw['tools'], kw['allowed_tools'], kw['skills']
        (['Bash', 'Read', 'Skill'], ['Read', 'Bash(git log:*)', 'Skill', 'mcp__host__show'], ['notes'])
        >>> kw['env']['ANTHROPIC_API_KEY'], kw['setting_sources'], kw['permission_mode']
        ('', [], 'dontAsk')
        """
        rules = (
            list(self.agent.tools)
            if self.agent.tools is not None
            else list(DFLT_BUILTINS)
        )
        if self.agent.skills and "Skill" not in rules:
            rules.append("Skill")
        builtins = sorted(
            {r.split("(", 1)[0] for r in rules if not r.startswith("mcp__")}
        )
        prompt = self.agent.prompt or self.agent.description
        kwargs: dict[str, Any] = {
            "system_prompt": (
                {"type": "preset", "preset": self.preset, "append": prompt}
                if self.preset
                else prompt
            ),
            "tools": builtins,
            "allowed_tools": rules + [self.full_name(t.name) for t in self.tools],
            "skills": list(self.agent.skills),
            "setting_sources": self.setting_sources,
            "strict_mcp_config": True,
            "permission_mode": self.permission_mode,
            "env": {**self.env, **self.credentials()},
            "include_partial_messages": self.include_partial_messages,
        }
        if self.agent.disallowed_tools:
            kwargs["disallowed_tools"] = list(self.agent.disallowed_tools)
        if self.disable_hooks:
            kwargs["settings"] = json.dumps({"disableAllHooks": True})
        optional = {
            "model": self.agent.model,
            "effort": self.effort,
            "cwd": self.cwd,
            "cli_path": self.cli_path,
            "max_turns": self.max_turns,
            "max_budget_usd": self.max_budget_usd,
            "resume": self.resume,
        }
        kwargs.update({k: v for k, v in optional.items() if v is not None})
        kwargs.update(self.sdk_options)
        return kwargs

    def build_options(self) -> Any:
        """``ClaudeAgentOptions`` with the host tools' in-process server (no session yet).

        Strict where ``realize_sdk`` is tolerant: an option the installed SDK does not
        know is an error, because dropping one (``skills``, ``setting_sources``) would
        widen what the session may do without saying so.
        """
        check_requirements({"claude_agent_sdk": "claude-agent-sdk"}, feature="converse")
        from claude_agent_sdk import ClaudeAgentOptions

        kwargs = self.option_kwargs()
        known = {f.name for f in dataclasses.fields(ClaudeAgentOptions)}
        unknown = sorted(set(kwargs) - known)
        if unknown:
            raise RuntimeError(
                f"the installed claude-agent-sdk has no option(s) {unknown}: upgrade "
                "it (converse needs tools=, skills= and effort=, e.g. >=0.2.189)"
            )
        servers = self._agent_servers()
        if self.tools:
            servers[self.server_name] = self._host_server()
        if servers:
            kwargs["mcp_servers"] = servers
        return ClaudeAgentOptions(**kwargs)

    def _agent_servers(self) -> dict:
        from coact.realize import _coerce_mcp_servers

        servers, warnings = _coerce_mcp_servers(self.agent.mcp_servers)
        if warnings:
            raise ValueError("; ".join(warnings))
        return servers

    def _host_server(self) -> Any:
        from claude_agent_sdk import create_sdk_mcp_server, tool

        def wrap(spec: HostTool):
            @tool(spec.name, spec.description or spec.name, dict(spec.input_schema))
            async def run(args):  # pragma: no cover - runs inside the SDK loop
                text, failed = await self.dispatch(spec.name, args)
                result = {"content": [{"type": "text", "text": text}]}
                return {**result, "is_error": True} if failed else result

            return run

        return create_sdk_mcp_server(
            self.server_name, tools=[wrap(t) for t in self.tools]
        )

    async def dispatch(self, name: str, args: Mapping) -> tuple[str, bool]:
        """Run one host tool through the current turn's ``call``: ``(text, failed)``.

        >>> conv = SdkConversation(AgentDefinition(name='a', description='d'))
        >>> asyncio.run(conv.dispatch('show', {}))
        ('Refused: no turn is running.', True)
        """
        call = self._call
        if call is None:
            return NO_TURN, True
        try:
            return str(await call(name, dict(args))), False
        except Exception as e:  # the session reads the failure as the tool's result
            return f"That did not work: {type(e).__name__}: {e}"[:2000], True

    # -- turns -------------------------------------------------------------

    async def _connect(self) -> Any:
        if self.client_factory is not None:
            client = self.client_factory(self)
        else:
            from claude_agent_sdk import ClaudeSDKClient

            client = ClaudeSDKClient(options=self.build_options())
        await client.connect()
        return client

    async def turn(self, text: str, call: ToolCall) -> AsyncIterator[dict]:
        """One turn: events until the turn ends (see the module docstring)."""
        async with self._lock:
            if self._client is None:
                self._client = await self._connect()
            self._call = call
            state = _TurnState()
            try:
                await self._client.query(text)
                async for message in self._client.receive_response():
                    for event in self._events(message, state):
                        yield event
            finally:
                self._call = None

    def _events(self, message: Any, state: _TurnState) -> Iterable[dict]:
        """SDK messages to events. Duck-typed on class names, so a test needs no SDK."""
        if getattr(message, "parent_tool_use_id", None):
            return  # a subagent's, not the turn's own
        kind = type(message).__name__
        if kind == "StreamEvent":
            yield from self._stream_events(getattr(message, "event", None) or {}, state)
        elif kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
            data = getattr(message, "data", None) or {}
            self.session_id = data.get("session_id") or self.session_id
            yield {
                "type": "session",
                "session_id": self.session_id,
                "model": data.get("model"),
                "claude_version": data.get("claude_code_version"),
                "key_source": data.get("apiKeySource"),
                "tools": list(data.get("tools") or []),
                "cwd": data.get("cwd"),
            }
        elif kind == "AssistantMessage":
            yield from self._assistant_events(message, state)
        elif kind == "UserMessage":
            content = getattr(message, "content", None)
            for block in content if isinstance(content, list) else []:
                if type(block).__name__ == "ToolResultBlock":
                    yield {
                        "type": "tool_result",
                        "id": block.tool_use_id,
                        "is_error": bool(block.is_error),
                    }
        elif kind == "ResultMessage":
            self.session_id = getattr(message, "session_id", None) or self.session_id
            is_error = bool(getattr(message, "is_error", False))
            yield {
                "type": "turn_end",
                "session_id": self.session_id,
                "duration_ms": getattr(message, "duration_ms", None),
                "num_turns": getattr(message, "num_turns", None),
                "stop_reason": getattr(message, "stop_reason", None),
                "usage": getattr(message, "usage", None),
                "cost_usd": getattr(message, "total_cost_usd", None),
                "is_error": is_error,
                "error": getattr(message, "result", None) if is_error else None,
            }

    @staticmethod
    def _stream_events(raw: Mapping, state: _TurnState) -> Iterable[dict]:
        if raw.get("type") == "message_start":
            state.current = (raw.get("message") or {}).get("id")
        delta = raw.get("delta") or {}
        if (
            raw.get("type") == "content_block_delta"
            and delta.get("type") == "text_delta"
        ):
            state.streamed.add(state.current)
            yield {"type": "text", "text": delta.get("text", ""), "delta": True}

    def _assistant_events(self, message: Any, state: _TurnState) -> Iterable[dict]:
        # Text after a tool result has been seen to arrive without deltas: then the whole
        # text is in the message, and it is sent once, whole.
        whole = getattr(message, "message_id", None) not in state.streamed
        for block in getattr(message, "content", None) or []:
            kind = type(block).__name__
            if kind == "TextBlock" and whole and block.text:
                yield {"type": "text", "text": block.text, "delta": False}
            elif kind == "ToolUseBlock":
                event = {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": _short(block.input),
                }
                if block.name in self._by_full:
                    event.update(host=True, tool=self._by_full[block.name])
                yield event

    async def interrupt(self) -> None:
        """Stop the running turn (its ``turn_end`` still arrives)."""
        if self._client is not None:
            await self._client.interrupt()

    async def close(self) -> None:
        """End the conversation. Its session can still be resumed by ``session_id``."""
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()

    async def __aenter__(self) -> "SdkConversation":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()


conversers.register("sdk", SdkConversation)
