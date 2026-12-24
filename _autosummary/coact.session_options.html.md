# coact.session_options

What a session of an agent definition may do, stated as Agent SDK options.

`allowed_tools` alone pre-approves tools; it neither removes the others nor says
which of the user’s settings apply. [`session_limits()`](#coact.session_options.session_limits) states the rest, and both
ways of running a definition use it ([`coact.realize()`](coact.html.md#coact.realize) with `backend='sdk'` and
[`coact.converse()`](coact.html.md#coact.converse)). They differ in two things: a task uses the definition’s own
`permission_mode` when it has one, a conversation the one its host gives; and `*` names
every built-in tool for a task, none for a conversation.

A definition that names skills loads the user’s and the project’s settings, where its
skills are found, so permission rules written there apply too: a user’s own rule for
`Bash` covers more than a definition’s `Bash(git log:*)`. One that names none loads
no settings, so what a user’s own rules deny is not denied there.

### Module Attributes

| [`ALL_TOOLS`](#coact.session_options.ALL_TOOLS)   | How an agent file names every tool.             |
|--------------------------------------------------------------|-------------------------------------------------|
| [`SKILL_TOOL`](#coact.session_options.SKILL_TOOL)  | The tool through which a session opens a skill. |

### Functions

| [`builtin_tools`](#coact.session_options.builtin_tools)(rules)                            | The built-in tools a list of permission rules names (MCP tools are not built in).                                            |
|--------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------|
| [`default_setting_sources`](#coact.session_options.default_setting_sources)(agent)                  | The settings a session loads: none, or the user's and the project's when the definition names skills, which are found there. |
| [`require_options`](#coact.session_options.require_options)(options_class, kwargs, \*, ...) | Raise when the installed SDK does not know one of the options in `kwargs`.                                                   |
| [`session_limits`](#coact.session_options.session_limits)(agent, rules, \*[, ...])         | The `ClaudeAgentOptions` fields that bound a session of `agent`.                                                             |

### coact.session_options.ALL_TOOLS *= '\*'*

How an agent file names every tool.

### coact.session_options.SKILL_TOOL *= 'Skill'*

The tool through which a session opens a skill.

### coact.session_options.builtin_tools(rules)

The built-in tools a list of permission rules names (MCP tools are not built in).

```pycon
>>> builtin_tools(['Read', 'Bash(git log:*)', 'Bash(git diff:*)', 'mcp__host__show'])
['Bash', 'Read']
```

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### coact.session_options.default_setting_sources(agent)

The settings a session loads: none, or the user’s and the project’s when the
definition names skills, which are found there.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### coact.session_options.require_options(options_class, kwargs, `*`, needed_by)

Raise when the installed SDK does not know one of the options in `kwargs`.

Leaving out one that bounds the session would widen what it may do without a word.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### coact.session_options.session_limits(agent, rules, `*`, setting_sources=None, disable_hooks=True, permission_mode='dontAsk')

The `ClaudeAgentOptions` fields that bound a session of `agent`.

`rules` are the tool rules the session is given: only the built-in tools they name
exist in it (plus `Skill` when the definition names skills).

```pycon
>>> ad = AgentDefinition(name='a', description='d', skills=['notes'])
>>> limits = session_limits(ad, ['Read', 'Bash(git log:*)'])
>>> limits['tools'], limits['skills'], limits['setting_sources']
(['Bash', 'Read', 'Skill'], ['notes'], ['user', 'project'])
>>> limits['strict_mcp_config'], limits['permission_mode'], limits['settings']
(True, 'dontAsk', '{"disableAllHooks": true}')
```

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]
