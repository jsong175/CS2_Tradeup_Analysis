"""The HTTP layer's per-request logging, against a fake session.

The point of `-v` is to tell a stalled pass from a slow one, so these pin that
a request logs a line on success, that a 429 logs the back-off, and that the
rate limiter's own sleeps only appear at DEBUG.
"""

from __future__ import annotations

import logging

import pytest

from cs2skins.http import HttpClient, RateLimitedError, RateLimiter


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"{}", url: str = "https://x/y"):
        self.status_code = status
        self.content = body
        self.text = body.decode()
        self.url = url
        self.headers = {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        import json

        if not self.content:
            raise ValueError("no body")
        return json.loads(self.content)


class _FakeSession:
    """Returns the scripted responses in order."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, dict(params or {})))
        return self.responses.pop(0)


def _client(responses, monkeypatch, rpm: float = 6000.0) -> HttpClient:
    # No real sleeping in tests; the back-off still gets logged.
    import cs2skins.http as http

    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    return HttpClient(
        user_agent="test",
        rate_limiter=RateLimiter(rpm, name="steam"),
        max_retries=3,
        backoff_initial=1.0,
        session=_FakeSession(responses),
    )


def test_each_request_logs_status_size_and_item(caplog, monkeypatch):
    client = _client([_FakeResponse(200, b'{"success": true}')], monkeypatch)
    with caplog.at_level(logging.INFO, logger="cs2skins.http"):
        client.get_json(
            "https://steamcommunity.com/market/priceoverview/",
            params={"appid": 730, "market_hash_name": "AK-47 | Redline (Field-Tested)"},
        )
    line = caplog.records[-1].getMessage()
    assert line.startswith("steam: ")
    assert "HTTP 200" in line
    # The item name is in the line; the other query params are not.
    assert "AK-47 | Redline (Field-Tested)" in line
    assert "appid" not in line
    assert " B in " in line or " kB in " in line


def test_a_429_logs_the_backoff_then_the_recovery(caplog, monkeypatch):
    client = _client(
        [_FakeResponse(429, b"null"), _FakeResponse(200, b'{"success": true}')],
        monkeypatch,
    )
    with caplog.at_level(logging.INFO, logger="cs2skins.http"):
        resp = client.get_json("https://steamcommunity.com/market/priceoverview/")

    messages = [r.getMessage() for r in caplog.records]
    assert any("HTTP 429" in m and "attempt 1/3" in m for m in messages)
    assert any("backing off" in m and "HTTP 429" in m for m in messages)
    assert any("HTTP 200" in m and "(attempt 2)" in m for m in messages)
    assert resp.attempts == 2
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_steams_null_body_is_logged_as_a_soft_failure(caplog, monkeypatch):
    client = _client(
        [_FakeResponse(200, b"null"), _FakeResponse(200, b'{"success": true}')],
        monkeypatch,
    )
    with caplog.at_level(logging.INFO, logger="cs2skins.http"):
        client.get_json("https://steamcommunity.com/market/priceoverview/")
    messages = [r.getMessage() for r in caplog.records]
    assert any("empty body" in m for m in messages)
    assert any("backing off" in m and "empty JSON body" in m for m in messages)


def test_giving_up_is_logged_at_error(caplog, monkeypatch):
    client = _client([_FakeResponse(429)] * 3, monkeypatch)
    with caplog.at_level(logging.INFO, logger="cs2skins.http"), pytest.raises(
        RateLimitedError
    ):
        client.get_json("https://steamcommunity.com/market/priceoverview/")
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert "giving up" in errors[-1].getMessage()
    assert "3 attempts" in errors[-1].getMessage()


def test_rate_limiter_sleeps_are_debug_only(caplog, monkeypatch):
    """At -v the limiter is silent; at -vv its waits explain the quiet gaps."""
    import cs2skins.http as http

    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    limiter = RateLimiter(60.0, name="steam")  # one per second
    limiter.wait()

    with caplog.at_level(logging.INFO, logger="cs2skins.http"):
        limiter.wait()
    assert not [r for r in caplog.records if "rate limit, sleeping" in r.getMessage()]

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="cs2skins.http"):
        limiter.wait()
    waits = [r for r in caplog.records if "rate limit, sleeping" in r.getMessage()]
    assert waits and waits[0].levelno == logging.DEBUG
    assert waits[0].getMessage().startswith("steam: ")


class _Clock:
    """A fake monotonic clock where sleeping advances time."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _clock(monkeypatch) -> _Clock:
    import cs2skins.http as http

    clock = _Clock()
    monkeypatch.setattr(http.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(http.time, "sleep", clock.sleep)
    return clock


def test_rolling_hour_budget_blocks_the_call_that_would_exceed_it(monkeypatch, caplog):
    """Steam's binding limit is per window, so the limiter caps per window.

    Three calls go straight through under a cap of three; the fourth has to
    wait until the first one falls out of the 60-minute window.
    """
    clock = _clock(monkeypatch)
    limiter = RateLimiter(6000.0, name="steam", max_per_hour=3)

    for _ in range(3):
        limiter.wait()
    assert limiter.budget_waits == 0
    assert limiter.used_in_window() == 3

    clock.now += 600  # ten minutes later the budget is still full
    with caplog.at_level(logging.INFO, logger="cs2skins.http"):
        limiter.wait()

    assert limiter.budget_waits == 1
    # Slept the remainder of the hour since the oldest call (3600 - 600).
    assert clock.slept[-1] == pytest.approx(3000.0, abs=1.0)
    assert any("hourly budget of 3 reached" in r.getMessage() for r in caplog.records)
    assert limiter.used_in_window() == 3  # oldest expired, newest added


def test_effective_rate_is_the_binding_limit():
    assert RateLimiter(10.0, max_per_hour=None).effective_per_minute == pytest.approx(10.0)
    # 170 per hour is 2.83/min, below the configured 3/min, so it binds.
    assert RateLimiter(3.0, max_per_hour=170).effective_per_minute == pytest.approx(170 / 60)
    # A generous cap leaves the per-minute rate in charge.
    assert RateLimiter(3.0, max_per_hour=10_000).effective_per_minute == pytest.approx(3.0)


def test_shrink_budget_learns_downward_with_a_floor(caplog):
    limiter = RateLimiter(3.0, name="steam", max_per_hour=100)
    with caplog.at_level(logging.WARNING, logger="cs2skins.http"):
        assert limiter.shrink_budget(0.75) == 75
        assert limiter.shrink_budget(0.75) == 56
        assert limiter.shrink_budget(0.01, floor=20) == 20
    assert limiter.max_per_hour == 20
    assert any("lowered 100 -> 75" in r.getMessage() for r in caplog.records)
    # No cap configured: nothing to shrink, and no error.
    assert RateLimiter(3.0).shrink_budget(0.5) is None


def test_nothing_is_logged_at_warning_level_on_a_clean_request(caplog, monkeypatch):
    """Without -v a healthy pass must stay quiet."""
    client = _client([_FakeResponse(200, b'{"ok": 1}')], monkeypatch)
    with caplog.at_level(logging.WARNING, logger="cs2skins.http"):
        client.get_json("https://api.skinport.com/v1/items")
    assert caplog.records == []
