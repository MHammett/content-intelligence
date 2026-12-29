"""Requests to a rate-limited host are spaced; every other host is untouched."""

import sys
import types
from unittest.mock import MagicMock

import pytest

from ci_core import http

SLOW = "https://history.state.gov/historicaldocuments/x"


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when something sleeps."""
    state = types.SimpleNamespace(now=100.0, slept=[])

    def _sleep(seconds):
        state.slept.append(seconds)
        state.now += seconds

    monkeypatch.setattr(
        http, "time", types.SimpleNamespace(monotonic=lambda: state.now, sleep=_sleep)
    )
    monkeypatch.setattr(http, "_host_next_start", {})
    return state


def test_a_burst_is_spaced_and_the_first_request_does_not_wait(clock):
    for _ in range(3):
        http._pace(SLOW)
    assert clock.slept == [5.0, 5.0]


def test_a_host_left_alone_long_enough_is_not_waited_for(clock):
    http._pace(SLOW)
    clock.now += 60
    http._pace(SLOW)
    assert clock.slept == []


def test_other_hosts_are_not_paced(clock):
    for _ in range(3):
        http._pace("https://www.archives.gov/x")
        http._pace("https://state.gov/x")
    assert clock.slept == []


def test_every_way_of_fetching_shares_one_clock(clock, monkeypatch):
    ok = MagicMock(status_code=200, is_redirect=False, headers={}, content=b"")
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = session.head.return_value = ok
    monkeypatch.setattr(http, "_os_trust_session", lambda: session)
    monkeypatch.setattr(http, "_cached_session", lambda *a: session)
    monkeypatch.setattr(http, "_guard", lambda url: None)
    monkeypatch.setattr(http, "_curl_trust_options", lambda opt: {})
    cffi = types.ModuleType("curl_cffi")
    cffi.requests = MagicMock()
    cffi.requests.get.return_value = ok
    const = types.ModuleType("curl_cffi.const")
    const.CurlOpt = object()
    monkeypatch.setitem(sys.modules, "curl_cffi", cffi)
    monkeypatch.setitem(sys.modules, "curl_cffi.const", const)

    http.os_trust_head(SLOW)
    http.os_trust_get(SLOW)
    monkeypatch.setattr(http, "_page_store", {"path": "x", "max_body_bytes": 1})
    http.safe_get(SLOW)
    http.impersonating_get(SLOW)
    assert clock.slept == [5.0, 5.0, 5.0]
