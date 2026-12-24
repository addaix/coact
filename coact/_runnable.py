"""What the realize backends for other frameworks share: the models that the definition's
selectors stand for, and the choices each runnable makes the same way.

Used by :mod:`coact.realize_litellm`, :mod:`coact.realize_crewai` and
:mod:`coact.realize_langgraph`. A new backend that names its models ``provider<sep>model``
takes :func:`model_map` and :class:`RunnableChoices` too.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from coact.base import AgentDefinition
from coact.policy import CompletionPolicy
from coact.realize import RealizeTarget, coerce_agents

#: The ``(provider, model)`` each coact model selector stands for: the one place to edit
#: when a provider retires a model. (Claude: https://platform.claude.com/docs/en/about-claude/model-deprecations)
#: An organisation without data retention cannot use Opus 5.6; it passes ``model_map=``.
SELECTOR_MODELS: dict[str, tuple[str, str]] = {
    "haiku": ("anthropic", "claude-haiku-5-5"),
    "sonnet": ("anthropic", "claude-sonnet-5-6"),
    "opus": ("anthropic", "claude-opus-5-6"),
    "inherit": ("openai", "gpt-4o-mini"),
}


def model_map(separator: str) -> dict[str, str]:
    """:data:`SELECTOR_MODELS` in a framework's own spelling.

    >>> model_map('/')['inherit'], model_map(':')['inherit']
    ('openai/gpt-4o-mini', 'openai:gpt-4o-mini')
    """
    return {k: separator.join(v) for k, v in SELECTOR_MODELS.items()}


class RunnableChoices:
    """Mixin of the runnables: which model, which tools. The fields it reads are the
    dataclass fields of each runnable."""

    agent_def: AgentDefinition
    model_map: dict
    default_model: str
    tools_map: Optional[dict] = None

    def __post_init__(self) -> None:
        # a caller's dict is neither shared with the agent nor changed by it
        self.model_map = dict(self.model_map)

    def resolve_model(self) -> str:
        """The model string for the definition's selector.

        A mapped selector wins; an explicit model string in ``model`` is used verbatim;
        otherwise ``default_model``. The lookup covers any hashable selector (so a
        ``model_map`` entry always applies if present).
        """
        model = self.agent_def.model
        if model in self.model_map:
            return self.model_map[model]
        return model or self.default_model

    def _wants_object(self) -> bool:
        """Whether the return contract asks for a JSON object, and for nothing else."""
        schema = self.agent_def.returns.schema()
        defs = schema.get("$defs") if isinstance(schema, dict) else None
        for _ in range(10):  # a recursive model puts its own schema behind a reference
            if not isinstance(schema, dict) or "$ref" not in schema:
                break
            name = str(schema["$ref"]).rpartition("/")[2]
            schema = defs.get(name) if isinstance(defs, dict) else None
        if not isinstance(schema, dict):  # none, or one that is just true or false
            return False
        kind = schema.get("type", "object" if "properties" in schema else None)
        return kind in ("object", ["object"])

    def _resolve_tools(self) -> tuple[list, list[str]]:
        """Split declared tool names into (bound values, unbound names) via tools_map."""
        if self.tools_map is None:
            return [], []
        names = self.agent_def.tools or []
        bound = [self.tools_map[name] for name in names if name in self.tools_map]
        return bound, [name for name in names if name not in self.tools_map]


def one_agent(
    target: RealizeTarget, *, backend: str, policy: Optional[CompletionPolicy]
) -> AgentDefinition:
    """The single definition that ``target`` holds; more than one is an error."""
    agents = coerce_agents(target, policy=policy)
    if len(agents) != 1:
        raise ValueError(
            f"backend={backend!r} realizes exactly one agent; got {len(agents)}. "
            "Realize each separately (topology is out of scope — DECISIONS D8)."
        )
    return agents[0]


def to_user_text(value: Any) -> str:
    """Render a non-string ``input_data`` as the user message — JSON when possible.

    JSON beats ``repr`` for a schema-aware model (``{"k": "v"}`` not ``{'k': 'v'}``);
    falls back to ``repr`` for anything not JSON-serializable.
    """
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)
