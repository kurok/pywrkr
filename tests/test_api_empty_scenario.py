"""Empty scenarios must be rejected before a worker can spin."""

import asyncio
from unittest.mock import AsyncMock

import pytest

import pywrkr
from pywrkr import api


@pytest.mark.parametrize("prebuilt", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_rejects_empty_scenario(monkeypatch, prebuilt, asynchronous):
    # Avoid entering the busy loop on an implementation that lacks validation.
    monkeypatch.setattr(api, "run_user_simulation", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(api, "run_benchmark", AsyncMock(side_effect=AssertionError))
    url = "http://127.0.0.1:1"
    options = {"scenario": pywrkr.Scenario(), "connections": 1, "duration": 0.05}
    if prebuilt:
        url = pywrkr.Config(url=url, **options)
        options = {}

    with pytest.raises(ValueError, match="at least one step"):
        if asynchronous:
            asyncio.run(pywrkr.arun(url, **options))
        else:
            pywrkr.run(url, **options)
