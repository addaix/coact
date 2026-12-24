# coact.util

Pure helpers for coact with no internal coact imports.

Small, reusable string/name utilities and a thin `check_requirements` helper
for the optional-dependency backends (Agent SDK, py2mcp/FastMCP, an LLM
provider). Kept dependency-free so every other coact module can import it.

### Functions

| [`agent_filename`](#coact.util.agent_filename)(name)                            | Return the safe `<name>.md` filename for an agent, rejecting unsafe names.            |
|--------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------|
| [`as_name_list`](#coact.util.as_name_list)(value)                             | A frontmatter list of names or tool rules: text becomes a list, the rest is as given. |
| [`check_requirements`](#coact.util.check_requirements)(modules, \*, feature)        | Verify optional dependencies are importable, else raise an actionable error.          |
| [`first_balanced_span`](#coact.util.first_balanced_span)(s[, opener, closer, start]) | Return the first depth-balanced `opener…closer` substring of `s` (from `start` on).   |
| [`import_object`](#coact.util.import_object)(ref)                              | Resolve a `'module.path:attr'` or `'module.path.attr'` reference.                     |
| [`parse_json_reply`](#coact.util.parse_json_reply)(text, \*[, objects_only])      | The JSON value in an LLM's reply, or `None` when there is none (or no text).          |
| [`safe_filename`](#coact.util.safe_filename)(name, \*[, suffix, kind])         | Return `f"{name}{suffix}"` after rejecting unsafe, path-bearing names.                |
| [`to_kebab_case`](#coact.util.to_kebab_case)(name)                             | Convert CamelCase / snake_case / spaces to kebab-case.                                |
| [`to_snake_case`](#coact.util.to_snake_case)(name)                             | Convert CamelCase / kebab-case / spaces to snake_case.                                |

### coact.util.agent_filename(name)

Return the safe `<name>.md` filename for an agent, rejecting unsafe names.

Agent names become files under `.claude/agents/`; a name carrying a path
separator or `..` could escape that directory (CWE-22 path traversal) on
write *or* read. Names must be a bare filename stem. Raises `ValueError` on
an empty, non-string, or path-bearing name — the check lives at the
filesystem boundary so in-memory [`AgentDefinition`](coact.base.html.md#coact.base.AgentDefinition)s stay
unconstrained.

```pycon
>>> agent_filename('ux-analyst')
'ux-analyst.md'
>>> agent_filename('../escape')
Traceback (most recent call last):
    ...
ValueError: unsafe agent name '../escape': ...
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### coact.util.as_name_list(value)

A frontmatter list of names or tool rules: text becomes a list, the rest is as given.

Text is split on commas and spaces outside parentheses, as `claude --allowedTools` is.
`None` stays `None`, whether the key is absent or has no value: the tools are the
default ones, where an empty list means none. A `coact:` block written this way is
read, though its validation still asks for a list, and so does the host for `mcpServers`.

```pycon
>>> as_name_list('Read, Grep'), as_name_list(['Read']), as_name_list(None)
(['Read', 'Grep'], ['Read'], None)
>>> as_name_list('Bash(git log:*, git diff:*) Read')
['Bash(git log:*, git diff:*)', 'Read']
>>> as_name_list('')
[]
```

* **Return type:**
  [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)

### coact.util.check_requirements(modules, `*`, feature)

Verify optional dependencies are importable, else raise an actionable error.

`modules` maps an importable module name to the pip target that provides
it (e.g. `{'claude_agent_sdk': 'claude-agent-sdk'}`). Raises
`ImportError` listing the exact `pip install` line for whatever is
missing — and, when some requirements *are* present, which ones — the
package-UX convention for optional backends (informative, actionable errors).

```pycon
>>> check_requirements({'json': 'json'}, feature='noop')  # importable -> no raise
```

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### coact.util.first_balanced_span(s, opener='{', closer='}', `*`, start=0)

Return the first depth-balanced `opener…closer` substring of `s` (from
`start` on).

Brackets inside double-quoted JSON strings are ignored, so a valid value
followed by prose that itself contains brackets is not over-captured (a
greedy `opener.*closer` would run to the *last* `closer` and fail to
parse). Returns `None` when no balanced span starts in `s`. Used by
[`parse_json_reply()`](#coact.util.parse_json_reply).

```pycon
>>> first_balanced_span('Result: {"a": 1}. Note: {braces}.')
'{"a": 1}'
>>> first_balanced_span('see [1, [2, 3]] end', '[', ']')
'[1, [2, 3]]'
>>> first_balanced_span('no brackets here') is None
True
```

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### coact.util.import_object(ref)

Resolve a `'module.path:attr'` or `'module.path.attr'` reference.

Prefer the `module:attr` form (unambiguous). Falls back to splitting on the
last dot for the dotted form.

```pycon
>>> import_object('json:dumps')
<function dumps at ...>
>>> import_object('os.path.join')
<function join at ...>
```

* **Return type:**
  [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)

### coact.util.parse_json_reply(text, `*`, objects_only=False)

The JSON value in an LLM’s reply, or `None` when there is none (or no text).

Tries the whole reply, with or without a code fence around it; then each top-level
`{...}` or `[...]` in it: one that the reply starts with, those that open a code
fence, the others. The first that parses wins. `objects_only` passes over everything
that is not a JSON object, a list of objects included.

No inner part is taken of one that does not parse or was cut off, since it would be a
fragment. What looks like prose is the limit of that: after `[0, `` or ``{a: ``, never
closed, reading goes on, and a fence at the start of a line is read even inside a
broken value. The other way round, after a lone ``{"` in prose only an answer in such
a fence is found.

```pycon
>>> parse_json_reply('Fill in {name}: {"a": 1}. Done {really}.')
{'a': 1}
>>> parse_json_reply('[1, 2]'), parse_json_reply('[1, 2]', objects_only=True)
([1, 2], None)
```

* **Return type:**
  [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)

### coact.util.safe_filename(name, `*`, suffix='', kind='name')

Return `f"{name}{suffix}"` after rejecting unsafe, path-bearing names.

Names that become files must be bare filename stems; one carrying a path
separator or `..` could escape its directory (CWE-22) on write *or* read.
Raises `ValueError` on an empty, non-string, or path-bearing name. `kind`
customizes the error wording for the caller’s domain. Shared by
[`agent_filename()`](#coact.util.agent_filename) (`.md` agents) and the publish axis (`.mcpb` bundles).

```pycon
>>> safe_filename('paths', suffix='.mcpb')
'paths.mcpb'
>>> safe_filename('../x', suffix='.mcpb')
Traceback (most recent call last):
    ...
ValueError: unsafe name '../x': ...
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### coact.util.to_kebab_case(name)

Convert CamelCase / snake_case / spaces to kebab-case.

```pycon
>>> to_kebab_case('UxAnalyst')
'ux-analyst'
>>> to_kebab_case('ux_analyst')
'ux-analyst'
>>> to_kebab_case('already-kebab')
'already-kebab'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### coact.util.to_snake_case(name)

Convert CamelCase / kebab-case / spaces to snake_case.

```pycon
>>> to_snake_case('UxAnalyst')
'ux_analyst'
>>> to_snake_case('ux-analyst')
'ux_analyst'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
