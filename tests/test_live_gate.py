"""The live-test gate: falsy env values must not opt in."""

import pytest

from conftest import _env_opted_in


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_truthy_values_opt_in(value):
    assert _env_opted_in({"COACT_RUN_REAL_LLM": value})


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_falsy_values_stay_off(value):
    assert not _env_opted_in({"COACT_RUN_REAL_LLM": value})


def test_unset_stays_off():
    assert not _env_opted_in({})
