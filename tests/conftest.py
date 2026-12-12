"""Shared pytest configuration.

Live ``real_llm`` tests (those that make a real API / agent-runtime call) are
**skipped by default** so the suite stays offline and CI never spends tokens. Opt
in explicitly, with credentials, by either:

* the ``--run-real-llm`` pytest flag, or
* ``COACT_RUN_REAL_LLM=1`` (also ``true``/``yes``/``on``; ``0``, ``false`` and the
  empty string stay off).

They run on demand only: the ``live`` GitHub workflow (``workflow_dispatch``)
sets the env var and supplies a key from a spend-capped workspace.
"""

import os

import pytest

_RUN_REAL_LLM_ENV = "COACT_RUN_REAL_LLM"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _env_opted_in(environ=None) -> bool:
    """True when ``COACT_RUN_REAL_LLM`` holds an explicit truthy value."""
    environ = os.environ if environ is None else environ
    return str(environ.get(_RUN_REAL_LLM_ENV, "")).strip().lower() in _TRUTHY


def pytest_addoption(parser):
    """Register the ``--run-real-llm`` opt-in flag."""
    parser.addoption(
        "--run-real-llm",
        action="store_true",
        default=False,
        help="run live real_llm tests (they call a real model and spend tokens)",
    )


def pytest_collection_modifyitems(config, items):
    """Skip every ``@pytest.mark.real_llm`` test unless explicitly opted in."""
    if config.getoption("--run-real-llm") or _env_opted_in():
        return
    skip_live = pytest.mark.skip(
        reason=f"live LLM test; pass --run-real-llm or set {_RUN_REAL_LLM_ENV}=1 "
        "(with credentials) to run"
    )
    for item in items:
        if "real_llm" in item.keywords:
            item.add_marker(skip_live)
