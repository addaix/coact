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
  the host's ``async (name, args)``: a host tool's body calls it. It returns the tool's
  text, or a mapping ``{"content": [...], "is_error": bool}`` passed through as the tool's
  result. It arrives with each turn, not at construction, so the host applies rules of
  its own per turn (refuse an acting tool after the session read untrusted text, ask a
  person, send the call to another process). Turns never overlap: a second ``turn`` waits
  for the first. A turn whose consumer stops reading is interrupted and drained, so the
  next turn never reads its leftovers.
- ``interrupt()`` stops the running turn; ``close()`` ends the conversation. A turn after
  ``close()`` resumes the same session.
- ``session_id`` is the session's id: ``None`` until the first turn started (or the
  ``resume=`` id it was opened with).

**Events** are JSON-ready dicts with a ``type`` (see :data:`EVENT_TYPES`). Only ``text``
and ``turn_end`` are guaranteed; the rest are reported when the runtime can see them:

- ``session``: at the start of a turn, what is answering (``session_id``, ``model``,
  ``claude_version``, ``key_source``, ``tools``, ``cwd``).
- ``text``: text as it is written (``delta: True``), or one whole piece (``delta: False``)
  when the runtime has no deltas for it.
- ``tool_use``: a tool the session called (``id``, ``name``, ``input``; for a host tool,
  ``host: True`` and ``tool``, the host's own name). Host tools are reported even when a
  subagent calls them; other subagent activity is not part of the turn.
- ``tool_result``: that call's result came back (``id``, ``is_error``).
- ``rate_limit``: how much of the plan's usage limits is used, when the runtime reports it
  (the Claude CLI does with each turn on a plan login): ``status`` (``allowed``,
  ``allowed_warning`` or ``rejected``), ``window`` (the window that applies, e.g.
  ``five_hour`` or ``seven_day``), ``used`` (0 to 1, or ``None``), ``resets_at`` (Unix
  seconds, or ``None``), and ``windows``: every window reported, by name, each with
  ``used``, ``resets_at`` and ``status``.
- ``turn_end``: the turn ended (``session_id``, ``duration_ms``, ``num_turns``,
  ``subtype``, ``stop_reason``, ``is_error``, ``error``; ``usage`` and ``cost_usd`` are
  ``None`` when the runtime does not report them).

**Seams** (keyword arguments of :func:`converse`):

- ``runtime=``: what runs the session. Default ``"sdk"``, the Claude Agent SDK's
  conversation client; register another in :data:`conversation_runtimes` (open-closed).
- ``credentials=``: where the session's credential comes from (:data:`Credentials`): a
  function returning the environment entries laid over the session's. Default
  :func:`plan_login`: blank any API key and provider route so the login already on the
  machine answers. Replacement: :func:`api_key`, a key the user brings. coact never reads
  a login. What a session reports of its payer is checked against what the provider
  allows, and the wrong payer is refused: its account before the first question is sent
  (:func:`check_account`), and the ``key_source`` each turn names (:func:`check_payer`).
- ``client_factory=`` (sdk runtime): how the SDK client is made; tests inject a fake.

What a conversation takes from the user's own setup is stated, not inherited: hooks off,
only the servers named, ``permission_mode='dontAsk'`` (nothing can be answered at a
terminal, so whatever is not allowed is refused), setting sources only when the
definition names skills (skills are found through them), unless the host says otherwise.
The return contract of a definition has no meaning in a conversation and is not wired.
By default the ``claude`` program is the one the installed SDK release ships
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
from coact.session_options import (
    SKILL_TOOL,
    default_setting_sources,
    require_options,
    session_limits,
)
from coact.util import check_requirements

#: What a host tool returns: its text, or an MCP-style result passed through.
ToolResult = Union[str, Mapping[str, Any]]
#: The host's tool-calling function: ``await call(name, args)``.
ToolCall = Callable[[str, Mapping], Awaitable[ToolResult]]
#: A credential provider: returns environment entries laid over the session's
#: environment. Optional attributes: ``expects`` (the ``key_source`` the session must
#: report), ``accepts`` (the only ones it may), ``refuses`` (one it must not) and
#: ``api_provider`` (the ``apiProvider`` its account must name).
Credentials = Callable[[], Mapping[str, str]]

#: Every event type a runtime may yield. ``text`` and ``turn_end`` are always produced.
EVENT_TYPES = ("session", "text", "tool_use", "tool_result", "rate_limit", "turn_end")

#: Registry of conversation runtimes (``converse(agent, runtime=<name>)``).
conversation_runtimes: Registry[Callable] = Registry("conversation_runtimes")

#: Names a model's API accepts for a tool (what acture's ``commandIdToToolName`` produces).
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Built-in tools a definition with ``tools=None`` gets: read-only, as ``realize_sdk``.
DFLT_BUILTINS = ("Read", "Grep", "Glob")
#: What a tool body returns when the host's ``call`` is used outside a turn.
NO_TURN = "Refused: no turn is running."
#: How long an abandoned or closing turn may take to wind down before the session is dropped.
DRAIN_TIMEOUT_S = 30.0
#: Options the runtime owns; ``sdk_options`` may not replace them.
_OWNED_OPTIONS = frozenset({"env", "mcp_servers"})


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
    >>> HostTool.coerce({'name': 'clear', 'inputSchema': {'type': 'object'}}).input_schema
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
        if "properties" not in tool.input_schema:
            # The SDK reads a schema without properties as a map of names to types.
            schema = {**tool.input_schema, "properties": {}}
            tool = dataclasses.replace(tool, input_schema=schema)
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

    Nothing starts until the first turn. ``kwargs`` go to the runtime (for ``"sdk"``,
    see :class:`SdkConversation`).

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

    impl = conversation_runtimes.get(runtime)
    if impl is None:
        available = ", ".join(sorted(conversation_runtimes))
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

#: Variables that make ``claude`` bill something other than the login: a key, or a
#: route to another provider or endpoint.
ROUTING_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_GATEWAY",
)


#: What a session reports as its key source when it holds no key (``oauth`` is the older
#: word). It says nothing of a provider route: :data:`ROUTING_VARS` are blanked for that,
#: and one that the ``env`` of the user's own settings sets shows in the session's account
#: (:func:`check_account`), but for a base URL, which shows nowhere. Nor can another
#: credential of the same kind that those settings set be told from the one meant.
#: Any other source (a variable, an ``apiKeyHelper`` of the settings, a key saved by a
#: Console login) is a key of an API account.
LOGIN_KEY_SOURCES = ("none", "oauth")
#: What an account names as its ``apiProvider`` when Anthropic itself answers.
ANTHROPIC_PROVIDER = "firstParty"


def plan_login() -> dict[str, str]:
    """The default: the login already on the machine answers (its plan pays).

    Blanks any API key and provider route the host's environment holds, because
    ``claude`` prefers those to the login. It reads nothing: the login stays where
    ``claude`` keeps it (on a server, ``CLAUDE_CODE_OAUTH_TOKEN`` is that login, and is
    left alone). A session that reports a key of any other origin, such as an
    ``apiKeyHelper`` in the user's settings, or a provider route set there, is stopped
    before the first question is sent (:func:`check_account`).

    >>> sorted(k for k, v in plan_login().items() if v == '') == sorted(ROUTING_VARS)
    True
    """
    return dict.fromkeys(ROUTING_VARS, "")


plan_login.refuses = "ANTHROPIC_API_KEY"  # type: ignore[attr-defined]
plan_login.accepts = LOGIN_KEY_SOURCES  # type: ignore[attr-defined]
plan_login.api_provider = ANTHROPIC_PROVIDER  # type: ignore[attr-defined]


def api_key(source: Union[str, Callable[[], str]] = "ANTHROPIC_API_KEY") -> Credentials:
    """A credential provider for a key the user brings (their API account pays).

    ``source`` is the name of an environment variable holding the key, or a function
    that returns it (a byok store, a secrets manager). The key is read when a session
    starts, never earlier, and is handed only to that session's environment, with the
    machine's login token and any provider route blanked.

    >>> env = api_key(lambda: 'sk-test')()
    >>> env['ANTHROPIC_API_KEY'], env['CLAUDE_CODE_OAUTH_TOKEN'], env['ANTHROPIC_BASE_URL']
    ('sk-test', '', '')
    >>> api_key('COACT_NO_SUCH_VAR')()
    Traceback (most recent call last):
    ...
    LookupError: no API key: the environment variable COACT_NO_SUCH_VAR is empty or unset
    """

    def provide() -> dict[str, str]:
        if callable(source):
            key, where = source(), "the key source"
        else:
            key = os.environ.get(source, "")
            where = f"the environment variable {source}"
        if not key:
            raise LookupError(f"no API key: {where} is empty or unset")
        return {
            **dict.fromkeys(ROUTING_VARS, ""),
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_API_KEY": key,
        }

    provide.expects = "ANTHROPIC_API_KEY"  # type: ignore[attr-defined]
    provide.api_provider = ANTHROPIC_PROVIDER  # type: ignore[attr-defined]
    return provide


def _rate_limit_event(info: Any) -> Optional[dict]:
    """A ``rate_limit`` event from the SDK's ``RateLimitInfo`` (duck-typed), or ``None``.

    >>> info = type('I', (), dict(status='allowed', rate_limit_type='seven_day',
    ...     utilization=None, resets_at=9, raw={'unifiedWindows': {'seven_day':
    ...     {'utilization': 0.42, 'resetsAt': 9, 'status': 'allowed'}}}))()
    >>> e = _rate_limit_event(info)
    >>> e['window'], e['used'], e['windows']['seven_day']['used']
    ('seven_day', 0.42, 0.42)
    """
    if info is None:
        return None

    def number(value: Any) -> Optional[float]:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    raw = getattr(info, "raw", None) or {}
    windows = {}
    for name, w in (raw.get("unifiedWindows") or {}).items():
        if isinstance(w, Mapping):
            windows[str(name)] = {
                "used": number(w.get("utilization")),
                "resets_at": number(w.get("resetsAt")),
                "status": w.get("status"),
            }
    window = getattr(info, "rate_limit_type", None)
    used = number(getattr(info, "utilization", None))
    if used is None and window in windows:
        used = windows[window]["used"]
    return {
        "type": "rate_limit",
        "status": getattr(info, "status", None),
        "window": window,
        "used": used,
        "resets_at": number(getattr(info, "resets_at", None)),
        "windows": windows,
    }


def check_payer(credentials: Credentials, key_source: Optional[str]) -> Optional[str]:
    """Why the reported ``key_source`` is the wrong payer for ``credentials``, or ``None``.

    A credential provider says what it allows in one of three attributes: ``expects`` (the
    one key source it stands for), ``accepts`` (the only ones it allows) or ``refuses``
    (one it rules out). With the first two, a session that reports no key source at all
    is wrong too.

    >>> check_payer(plan_login, 'none') is None
    True
    >>> check_payer(plan_login, 'ANTHROPIC_API_KEY')
    'the session is billed through ANTHROPIC_API_KEY, which these credentials rule out'
    >>> check_payer(plan_login, 'apiKeyHelper')
    "the session holds a key from 'apiKeyHelper', which these credentials rule out: remove that key, or pass credentials=api_key(...)"
    >>> check_payer(api_key(lambda: 'k'), 'none')
    "the session reports key source 'none', not ANTHROPIC_API_KEY as these credentials require"
    """
    expects = getattr(credentials, "expects", None)
    accepts = getattr(credentials, "accepts", None)
    refuses = getattr(credentials, "refuses", None)
    if key_source is None:
        if expects or accepts:
            return "the session does not report its key source, so its payer is unknown"
        return None
    if expects and key_source != expects:
        return (
            f"the session reports key source {key_source!r}, not {expects} as these "
            "credentials require"
        )
    if refuses and key_source == refuses:
        return (
            f"the session is billed through {refuses}, which these credentials rule out"
        )
    if accepts and key_source not in accepts:
        return (
            f"the session holds a key from {key_source!r}, which these credentials rule "
            "out: remove that key, or pass credentials=api_key(...)"
        )
    return None


def check_account(
    credentials: Credentials, account: Optional[Mapping[str, Any]]
) -> Optional[str]:
    """Why the ``account`` a session reports when it opens, before any question, is the
    wrong payer for ``credentials``, or ``None``.

    ``apiProvider`` must be the credentials' ``api_provider``, when they name one, and then
    no token of :data:`ROUTING_VARS` may stand in for the login or the key. (An
    organisation's gateway is a provider of its own too: for a session that is to go
    through it, pass credentials that name no ``api_provider``.) The key source is judged by
    :func:`check_payer`. An account that says none of this (another version of ``claude``)
    gives ``None``: the first message of the turn is checked as well.

    >>> login = {'subscriptionType': 'Claude Max', 'apiProvider': 'firstParty'}
    >>> check_account(plan_login, login) is None, check_account(plan_login, {}) is None
    (True, True)
    >>> check_account(plan_login, {'apiProvider': 'bedrock'})
    "the session is billed through 'bedrock', which these credentials rule out: look for that route in your Claude settings (their env) or sign-in"
    >>> check_account(plan_login, {**login, 'apiKeySource': 'apiKeyHelper'})
    "the session holds a key from 'apiKeyHelper', which these credentials rule out: remove that key, or pass credentials=api_key(...)"
    """
    if not isinstance(account, Mapping):
        return None
    token, route = account.get("tokenSource"), account.get("apiProvider")
    if token in ROUTING_VARS:
        route = token
    wanted = getattr(credentials, "api_provider", None)
    if wanted and route and route != wanted:
        return (
            f"the session is billed through {route!r}, which these credentials rule out: "
            "look for that route in your Claude settings (their env) or sign-in"
        )
    # An account of a login, or of Anthropic itself, that names no key has none.
    keyless = "none" if token or route == ANTHROPIC_PROVIDER else None
    key_source = account.get("apiKeySource") or keyless
    return None if key_source is None else check_payer(credentials, key_source)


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


def _as_result(said: ToolResult) -> dict:
    """A host tool's answer as the MCP result the SDK expects."""
    if isinstance(said, Mapping):
        return dict(said)
    return {"content": [{"type": "text", "text": str(said)}]}


@dataclass
class _TurnState:
    """What one turn has streamed: the message being streamed, the ids of the messages
    whose text arrived as deltas (so their whole text is not sent again), and whether
    the turn has ended."""

    current: Optional[str] = None
    streamed: set = dataclasses.field(default_factory=set)
    ended: bool = False


class SdkConversation:
    """A conversation on the Claude Agent SDK's conversation client (``ClaudeSDKClient``).

    Host tools become one in-process MCP server (``server_name``), so their full names
    are ``mcp__<server_name>__<name>``. Every option the session would otherwise take from
    the user's own settings is stated here: ``setting_sources`` defaults to none, or to
    ``["user", "project"]`` when the definition names skills (they are found there; hooks
    stay off with ``disable_hooks``). ``sdk_options`` passes any other
    ``ClaudeAgentOptions`` field through, checked against the installed SDK; it may not
    replace ``env`` (use ``env=``) or ``mcp_servers`` (the definition's own).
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
        setting_sources: Optional[Iterable[str]] = None,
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
        owned = _OWNED_OPTIONS & set(sdk_options or {})
        if owned:
            raise ValueError(
                f"sdk_options may not set {sorted(owned)}: pass env= for the "
                "environment; MCP servers come from the definition and the host tools"
            )
        self.agent = agent
        self.tools = [HostTool.coerce(t) for t in tools]
        self.credentials = credentials
        self.env = dict(env or {})
        self.cwd, self.preset, self.effort = cwd, preset, effort
        if setting_sources is None:
            setting_sources = default_setting_sources(agent)
        self.setting_sources = list(setting_sources)
        self.disable_hooks, self.permission_mode = disable_hooks, permission_mode
        self.cli_path, self.max_turns = cli_path, max_turns
        self.max_budget_usd = max_budget_usd
        self.server_name = server_name
        self.include_partial_messages = include_partial_messages
        self.sdk_options = dict(sdk_options or {})
        self.client_factory = client_factory
        self.session_id: Optional[str] = resume
        self._client: Any = None
        self._call: Optional[ToolCall] = None
        self._interrupt_pending = False
        self._lock = asyncio.Lock()
        self._by_full = {self._full_name(t.name): t.name for t in self.tools}
        self._agent_servers()  # a bad server list fails here, not at the first turn

    def _full_name(self, name: str) -> str:
        return f"mcp__{self.server_name}__{name}"

    # -- options -----------------------------------------------------------

    def _option_kwargs(self) -> dict[str, Any]:
        """The ``ClaudeAgentOptions`` fields, before the host tools' server is built.

        >>> ad = AgentDefinition(name='a', description='d', prompt='Be brief.',
        ...                      tools=['Read', 'Bash(git log:*)'], skills=['notes'])
        >>> kw = SdkConversation(ad, tools=[{'name': 'show'}])._option_kwargs()
        >>> kw['tools'], kw['allowed_tools'], kw['skills']
        (['Bash', 'Read', 'Skill'], ['Read', 'Bash(git log:*)', 'Skill', 'mcp__host__show'], ['notes'])
        >>> kw['env']['ANTHROPIC_API_KEY'], kw['setting_sources'], kw['permission_mode']
        ('', ['user', 'project'], 'dontAsk')
        """
        rules = (
            list(self.agent.tools)
            if self.agent.tools is not None
            else list(DFLT_BUILTINS)
        )
        if self.agent.skills and SKILL_TOOL not in rules:
            rules.append(SKILL_TOOL)
        prompt = self.agent.prompt or self.agent.description
        kwargs: dict[str, Any] = {
            "system_prompt": (
                {"type": "preset", "preset": self.preset, "append": prompt}
                if self.preset
                else prompt
            ),
            **session_limits(
                self.agent,
                rules,
                setting_sources=self.setting_sources,
                disable_hooks=self.disable_hooks,
                permission_mode=self.permission_mode,
            ),
            "allowed_tools": rules + [self._full_name(t.name) for t in self.tools],
            "env": {**self.env, **self.credentials()},
            "include_partial_messages": self.include_partial_messages,
        }
        if self.agent.disallowed_tools:
            kwargs["disallowed_tools"] = list(self.agent.disallowed_tools)
        optional = {
            "model": self.agent.model,
            "effort": self.effort,
            "cwd": self.cwd,
            "cli_path": self.cli_path,
            "max_turns": self.max_turns,
            "max_budget_usd": self.max_budget_usd,
            # a reconnect after close() resumes the same session
            "resume": self.session_id,
        }
        kwargs.update({k: v for k, v in optional.items() if v is not None})
        kwargs.update(self.sdk_options)
        return kwargs

    def _build_options(self) -> Any:
        """``ClaudeAgentOptions`` with the host tools' in-process server (no session yet).

        An option the installed SDK does not know is an error, because dropping one
        (``skills``, ``setting_sources``) would widen what the session may do without
        saying so.
        """
        check_requirements({"claude_agent_sdk": "claude-agent-sdk"}, feature="converse")
        from claude_agent_sdk import ClaudeAgentOptions

        kwargs = self._option_kwargs()
        require_options(ClaudeAgentOptions, kwargs, needed_by="converse")
        servers = self._agent_servers()
        if self.tools:
            servers[self.server_name] = self._host_server()
        if servers:
            kwargs["mcp_servers"] = servers
        return ClaudeAgentOptions(**kwargs)

    def _agent_servers(self) -> dict:
        from coact.realize import coerce_mcp_servers

        servers, warnings = coerce_mcp_servers(self.agent.mcp_servers)
        if warnings:
            raise ValueError("; ".join(warnings))
        if self.tools and self.server_name in servers:
            raise ValueError(
                f"the definition already has an MCP server named {self.server_name!r}: "
                "pass another server_name= for the host tools"
            )
        return servers

    def _host_server(self) -> Any:
        from claude_agent_sdk import create_sdk_mcp_server, tool

        def wrap(spec: HostTool):
            @tool(spec.name, spec.description or spec.name, dict(spec.input_schema))
            async def run(args):  # pragma: no cover - runs inside the SDK loop
                return await self._dispatch(spec.name, args)

            return run

        return create_sdk_mcp_server(
            self.server_name, tools=[wrap(t) for t in self.tools]
        )

    async def _dispatch(self, name: str, args: Mapping) -> dict:
        """Run one host tool through the current turn's ``call``: an MCP tool result.

        >>> conv = SdkConversation(AgentDefinition(name='a', description='d'))
        >>> asyncio.run(conv._dispatch('show', {}))['is_error']
        True
        """
        call = self._call
        if call is None:
            return {**_as_result(NO_TURN), "is_error": True}
        try:
            return _as_result(await call(name, dict(args)))
        except Exception as e:  # the session reads the failure as the tool's result
            said = f"That did not work: {type(e).__name__}: {e}"[:2000]
            return {**_as_result(said), "is_error": True}

    # -- turns -------------------------------------------------------------

    async def _connect(self) -> Any:
        if self.client_factory is not None:
            client = self.client_factory(self)
        else:
            from claude_agent_sdk import ClaudeSDKClient

            client = ClaudeSDKClient(options=self._build_options())
        await client.connect()
        return client

    async def _account(self) -> Optional[Mapping[str, Any]]:
        """What the session says of its account, known as soon as it is connected."""
        server_info = getattr(self._client, "get_server_info", None)
        info = await server_info() if server_info is not None else None
        return (info or {}).get("account")

    async def _drop_client(self) -> None:
        """Forget the client (failed, stuck or closed); the next turn resumes the session."""
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), DRAIN_TIMEOUT_S)
            except Exception:  # it is being thrown away
                pass

    async def _stop_client(self) -> None:
        """Interrupt the turn under way, then forget the client: it may not go on."""
        self._call = None  # no host tool runs for it any more
        try:
            await asyncio.wait_for(self._client.interrupt(), DRAIN_TIMEOUT_S)
        except Exception:  # it is being thrown away
            pass
        await self._drop_client()

    async def _wind_down(self, state: _TurnState) -> None:
        """A turn left before its end: interrupt it and read to its end, so the next
        turn does not read this one's messages. A session that will not end is dropped."""

        async def drain():
            await self._client.interrupt()
            async for message in self._client.receive_response():
                for _ in self._events(message, state):
                    pass

        try:
            await asyncio.wait_for(drain(), DRAIN_TIMEOUT_S)
        except Exception:
            await self._drop_client()

    async def turn(self, text: str, call: ToolCall) -> AsyncIterator[dict]:
        """One turn: events until the turn ends (see the module docstring)."""
        async with self._lock:
            state = _TurnState()
            try:
                if self._client is None:
                    self._client = await self._connect()
                    wrong = check_account(self.credentials, await self._account())
                    if wrong:
                        raise PermissionError(wrong)
                self._call = call
                await self._client.query(text)
                if self._interrupt_pending:
                    await self._client.interrupt()
                async for message in self._client.receive_response():
                    for event in self._events(message, state):
                        if event["type"] == "session":
                            wrong = check_payer(self.credentials, event["key_source"])
                            if wrong:
                                await self._stop_client()
                                raise PermissionError(wrong)
                        yield event
            except (Exception, asyncio.CancelledError):
                # the client's state is unknown: drop it, the next turn resumes
                if self._client is not None and not state.ended:
                    await asyncio.shield(self._drop_client())
                raise
            finally:
                if self._client is not None and not state.ended:
                    # the consumer stopped reading (GeneratorExit): wind the turn down
                    await asyncio.shield(self._wind_down(state))
                self._call = None
                self._interrupt_pending = False

    def _events(self, message: Any, state: _TurnState) -> Iterable[dict]:
        """SDK messages to events. Duck-typed on class names, so a test needs no SDK."""
        kind = type(message).__name__
        if getattr(message, "parent_tool_use_id", None):
            # a subagent's: only its use of host tools is the host's business
            if kind == "AssistantMessage":
                for event in self._assistant_events(message, state, text=False):
                    if event.get("host"):
                        yield event
            return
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
        elif kind == "RateLimitEvent":
            event = _rate_limit_event(getattr(message, "rate_limit_info", None))
            if event:
                yield event
        elif kind == "ResultMessage":
            state.ended = True
            self.session_id = getattr(message, "session_id", None) or self.session_id
            is_error = bool(getattr(message, "is_error", False))
            errors = "; ".join(map(str, getattr(message, "errors", None) or []))
            yield {
                "type": "turn_end",
                "session_id": self.session_id,
                "duration_ms": getattr(message, "duration_ms", None),
                "num_turns": getattr(message, "num_turns", None),
                "subtype": getattr(message, "subtype", None),
                "stop_reason": getattr(message, "stop_reason", None),
                "usage": getattr(message, "usage", None),
                "cost_usd": getattr(message, "total_cost_usd", None),
                "is_error": is_error,
                "error": (
                    (getattr(message, "result", None) or errors or None)
                    if is_error
                    else None
                ),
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

    def _assistant_events(
        self, message: Any, state: _TurnState, *, text: bool = True
    ) -> Iterable[dict]:
        # Text after a tool result has been seen to arrive without deltas: then the whole
        # text is in the message, and it is sent once, whole.
        whole = text and getattr(message, "message_id", None) not in state.streamed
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
        """Stop the running turn (its ``turn_end`` still arrives). Pressed before the
        session has started, it takes effect as soon as the turn is sent."""
        if not self._lock.locked():
            return
        if self._client is not None:
            await self._client.interrupt()
        else:
            self._interrupt_pending = True

    async def close(self) -> None:
        """End the conversation: a running turn is interrupted and allowed to end first.
        The session can be resumed by ``session_id``, and a later ``turn`` does so."""
        await self.interrupt()
        try:
            await asyncio.wait_for(self._lock.acquire(), DRAIN_TIMEOUT_S)
        except asyncio.TimeoutError:
            await self._drop_client()
            return
        try:
            await self._drop_client()
        finally:
            self._lock.release()

    async def __aenter__(self) -> "SdkConversation":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()


conversation_runtimes.register("sdk", SdkConversation)
