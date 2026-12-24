"""Pure helpers for coact with no internal coact imports.

Small, reusable string/name utilities and a thin ``check_requirements`` helper
for the optional-dependency backends (Agent SDK, py2mcp/FastMCP, an LLM
provider). Kept dependency-free so every other coact module can import it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import Any, Optional


def as_name_list(value: Any) -> Any:
    """A frontmatter list of names or tool rules: text becomes a list, the rest is as given.

    Text is split on commas and spaces outside parentheses, as ``claude --allowedTools`` is.
    ``None`` stays ``None``, whether the key is absent or has no value: the tools are the
    default ones, where an empty list means none. A ``coact:`` block written this way is
    read, though its validation still asks for a list, and so does the host for ``mcpServers``.

    >>> as_name_list('Read, Grep'), as_name_list(['Read']), as_name_list(None)
    (['Read', 'Grep'], ['Read'], None)
    >>> as_name_list('Bash(git log:*, git diff:*) Read')
    ['Bash(git log:*, git diff:*)', 'Read']
    >>> as_name_list('')
    []
    """
    if not isinstance(value, str):
        return value
    names, depth = [""], 0
    for char in value:
        depth = max(0, depth + (char == "(") - (char == ")"))
        if depth == 0 and (char == "," or char.isspace()):
            names.append("")
        else:
            names[-1] += char
    return [name for name in names if name]


def to_kebab_case(name: str) -> str:
    """Convert CamelCase / snake_case / spaces to kebab-case.

    >>> to_kebab_case('UxAnalyst')
    'ux-analyst'
    >>> to_kebab_case('ux_analyst')
    'ux-analyst'
    >>> to_kebab_case('already-kebab')
    'already-kebab'
    """
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", name)
    s = re.sub(r"[\s_]+", "-", s)
    return s.lower().strip("-")


def to_snake_case(name: str) -> str:
    """Convert CamelCase / kebab-case / spaces to snake_case.

    >>> to_snake_case('UxAnalyst')
    'ux_analyst'
    >>> to_snake_case('ux-analyst')
    'ux_analyst'
    """
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"[\s-]+", "_", s)
    return s.lower().strip("_")


def safe_filename(name: str, *, suffix: str = "", kind: str = "name") -> str:
    """Return ``f"{name}{suffix}"`` after rejecting unsafe, path-bearing names.

    Names that become files must be bare filename stems; one carrying a path
    separator or ``..`` could escape its directory (CWE-22) on write *or* read.
    Raises ``ValueError`` on an empty, non-string, or path-bearing name. ``kind``
    customizes the error wording for the caller's domain. Shared by
    :func:`agent_filename` (``.md`` agents) and the publish axis (``.mcpb`` bundles).

    >>> safe_filename('paths', suffix='.mcpb')
    'paths.mcpb'
    >>> safe_filename('../x', suffix='.mcpb')  # doctest: +ELLIPSIS
    Traceback (most recent call last):
        ...
    ValueError: unsafe name '../x': ...
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{kind} must be a non-empty string, got {name!r}")
    unsafe = (
        name in (".", "..")
        or name != Path(name).name
        or any(sep in name for sep in ("/", "\\"))
        or "\x00" in name
    )
    if unsafe:
        raise ValueError(
            f"unsafe {kind} {name!r}: must be a bare filename stem "
            "(no '/', '\\', '..', or path separators)"
        )
    return f"{name}{suffix}"


def agent_filename(name: str) -> str:
    """Return the safe ``<name>.md`` filename for an agent, rejecting unsafe names.

    Agent names become files under ``.claude/agents/``; a name carrying a path
    separator or ``..`` could escape that directory (CWE-22 path traversal) on
    write *or* read. Names must be a bare filename stem. Raises ``ValueError`` on
    an empty, non-string, or path-bearing name — the check lives at the
    filesystem boundary so in-memory :class:`~coact.base.AgentDefinition`\\ s stay
    unconstrained.

    >>> agent_filename('ux-analyst')
    'ux-analyst.md'
    >>> agent_filename('../escape')  # doctest: +ELLIPSIS
    Traceback (most recent call last):
        ...
    ValueError: unsafe agent name '../escape': ...
    """
    return safe_filename(name, suffix=".md", kind="agent name")


def first_balanced_span(
    s: str, opener: str = "{", closer: str = "}", *, start: int = 0
) -> Optional[str]:
    """Return the first depth-balanced ``opener…closer`` substring of ``s`` (from
    ``start`` on).

    Brackets inside double-quoted JSON strings are ignored, so a valid value
    followed by prose that itself contains brackets is not over-captured (a
    greedy ``opener.*closer`` would run to the *last* ``closer`` and fail to
    parse). Returns ``None`` when no balanced span starts in ``s``. Used by
    :func:`parse_json_reply`.

    >>> first_balanced_span('Result: {"a": 1}. Note: {braces}.')
    '{"a": 1}'
    >>> first_balanced_span('see [1, [2, 3]] end', '[', ']')
    '[1, [2, 3]]'
    >>> first_balanced_span('no brackets here') is None
    True
    """
    start = s.find(opener, start)
    if start < 0:
        return None
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return s[start : i + 1]
    return None


def parse_json_reply(text: Any, *, objects_only: bool = False) -> Any:
    """The JSON value in an LLM's reply, or ``None`` when there is none (or no text).

    Tries the whole reply, with or without a code fence around it; then each top-level
    ``{...}`` or ``[...]`` in it: one that the reply starts with, those that open a code
    fence, the others. The first that parses wins. ``objects_only`` passes over everything
    that is not a JSON object, a list of objects included.

    No inner part is taken of one that does not parse or was cut off, since it would be a
    fragment. What looks like prose is the limit of that: after ``[0, `` or ``{a: ``, never
    closed, reading goes on, and a fence at the start of a line is read even inside a
    broken value. The other way round, after a lone ``{"`` in prose only an answer in such
    a fence is found.

    >>> parse_json_reply('Fill in {name}: {"a": 1}. Done {really}.')
    {'a': 1}
    >>> parse_json_reply('[1, 2]'), parse_json_reply('[1, 2]', objects_only=True)
    ([1, 2], None)
    """
    if not isinstance(text, str):
        return None
    text = text.strip()
    whole = [text]
    if text.startswith("```") and text.endswith("```"):
        body = text[3:-3]
        whole += [body, re.sub(r"^[\w-]+", "", body)]  # without its language tag
    first = {0} | {m.end() for m in re.finditer(r"```[\w-]*\s*(?=[{\[])", text)}
    found = dict(_top_level_spans(text)) | dict(_fenced_spans(text))
    spans = sorted(found.items(), key=lambda span: (span[0] not in first, span[0]))
    # A number or a word is an answer only when it is the whole reply.
    for candidate in [*whole, *(span for _, span in spans)]:
        try:
            value = json.loads(candidate)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) or not objects_only:
            return value
    return None


#: How many brackets that are never closed (or fences within the span of an earlier one)
#: a reply may have before the rest is given up: each costs a scan of what follows.
_MAX_UNCLOSED = 20
_CLOSERS = {"{": "}", "[": "]"}


def _fenced_spans(s: str) -> Iterator[tuple[int, str]]:
    """The balanced span that opens each code fence at the start of a line, whatever
    stands before it: such a fence is never inside a JSON string, which has no raw line
    breaks."""
    unclosed = end = 0
    for match in re.finditer(r"^[ \t]*```[\w-]*\s*(?=([{\[]))", s, re.MULTILINE):
        opener = match.group(1)
        span = first_balanced_span(s, opener, _CLOSERS[opener], start=match.end())
        if span is not None:
            yield match.end(), span
        if span is None or match.end() < end:
            unclosed += 1
            if unclosed > _MAX_UNCLOSED:
                return
        end = max(end, match.end() + len(span or ""))


def _top_level_spans(s: str) -> Iterator[tuple[int, str]]:
    """Each top-level balanced ``{...}`` or ``[...]`` of ``s``, with where it starts.

    An opener that is never closed is JSON cut off when a string, an object or a list
    follows it, and nothing after it is taken; else it is prose, as in ``[0, 1)``."""
    at = unclosed = 0
    while match := re.compile(r"[{\[]").search(s, at):
        start, opener = match.start(), match.group()
        span = first_balanced_span(s, opener, _CLOSERS[opener], start=start)
        if span is not None:
            yield start, span
            at = start + len(span)
            continue
        unclosed += 1
        if unclosed > _MAX_UNCLOSED or re.compile(r'\s*["{\[]').match(s, start + 1):
            return
        at = start + 1


def import_object(ref: str) -> Any:
    """Resolve a ``'module.path:attr'`` or ``'module.path.attr'`` reference.

    Prefer the ``module:attr`` form (unambiguous). Falls back to splitting on the
    last dot for the dotted form.

    >>> import_object('json:dumps')  # doctest: +ELLIPSIS
    <function dumps at ...>
    >>> import_object('os.path.join')  # doctest: +ELLIPSIS
    <function join at ...>
    """
    if ":" in ref:
        module_name, _, attr = ref.partition(":")
    else:
        module_name, _, attr = ref.rpartition(".")
    if not module_name or not attr:
        raise ValueError(
            f"Invalid object reference {ref!r}; expected 'module:attr' "
            f"or 'module.path.attr'."
        )
    module = import_module(module_name)
    obj = module
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def check_requirements(
    modules: dict[str, str],
    *,
    feature: str,
) -> None:
    """Verify optional dependencies are importable, else raise an actionable error.

    ``modules`` maps an importable module name to the pip target that provides
    it (e.g. ``{'claude_agent_sdk': 'claude-agent-sdk'}``). Raises
    ``ImportError`` listing the exact ``pip install`` line for whatever is
    missing — and, when some requirements *are* present, which ones — the
    package-UX convention for optional backends (informative, actionable errors).

    >>> check_requirements({'json': 'json'}, feature='noop')  # importable -> no raise
    """
    missing: list[str] = []
    present: list[str] = []
    for module_name, pip_target in modules.items():
        try:
            import_module(module_name)
            present.append(module_name)
        except ImportError:
            missing.append(pip_target)
    if missing:
        already = f" (already present: {', '.join(sorted(present))})" if present else ""
        raise ImportError(
            f"The {feature!r} feature needs optional dependencies that are not "
            f"installed{already}. Install them with:\n\n    "
            f"pip install {' '.join(sorted(set(missing)))}\n"
        )
