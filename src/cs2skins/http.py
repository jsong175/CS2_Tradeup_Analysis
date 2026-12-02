"""Shared HTTP layer: rate limiting, backoff, and raw payload archiving.

Rate limiting is mandatory in every client, so it lives here rather than in the
venue modules. Defaults are deliberately polite: a full Steam pass of a few
thousand items taking hours is acceptable.

Every successful pull is written to data/raw as an immutable timestamped file
and recorded in the raw_ingest table, so a parsing bug can be fixed and replayed
without re-hitting any API.
"""

from __future__ import annotations

import gzip
import json
import logging
import time
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("cs2skins.http")

# HTTP statuses worth retrying. 429 is rate limiting; 5xx is the server.
RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504, 520, 522, 524})


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RateLimiter:
    """Two limits in one: a minimum gap between calls, and a rolling-hour budget.

    One instance per venue, shared by every request to that venue, so a pass
    over thousands of items cannot burst past either limit.

    The rolling budget exists because Steam's market endpoints do not enforce a
    per-minute rate. Measured 2026-11-08/09: a perfectly even 10/min stream was
    cut off after 263 requests in 31 minutes, and after 44 and about 60 on
    other occasions, each time followed by hours of 429. The binding limit is
    requests per window, so that is what gets capped, independently of how the
    rate is configured.
    """

    WINDOW_SECONDS = 3600.0

    def __init__(
        self,
        requests_per_minute: float,
        name: str = "",
        max_per_hour: int | None = None,
    ) -> None:
        if requests_per_minute <= 0:
            raise ValueError(f"requests_per_minute must be positive, got {requests_per_minute}")
        if max_per_hour is not None and max_per_hour <= 0:
            raise ValueError(f"max_per_hour must be positive, got {max_per_hour}")
        self.name = name
        self.min_interval = 60.0 / float(requests_per_minute)
        self.max_per_hour = max_per_hour
        self._last: float | None = None
        self._window: deque[float] = deque()
        self.waited_seconds = 0.0
        self.budget_waits = 0
        self.calls = 0

    @property
    def effective_per_minute(self) -> float:
        """The rate the pass will actually sustain, whichever limit binds."""
        by_rate = 60.0 / self.min_interval
        if self.max_per_hour is None:
            return by_rate
        return min(by_rate, self.max_per_hour / 60.0)

    def _prune(self, now: float) -> None:
        cutoff = now - self.WINDOW_SECONDS
        while self._window and self._window[0] <= cutoff:
            self._window.popleft()

    def wait(self) -> None:
        now = time.monotonic()

        # Rolling-hour budget first: this can mean a long sleep.
        if self.max_per_hour is not None:
            self._prune(now)
            if len(self._window) >= self.max_per_hour:
                sleep_for = self.WINDOW_SECONDS - (now - self._window[0])
                if sleep_for > 0:
                    self.budget_waits += 1
                    log.info(
                        "%s: hourly budget of %d reached, sleeping %.0fs until the "
                        "window frees up",
                        self.name, self.max_per_hour, sleep_for,
                    )
                    time.sleep(sleep_for)
                    self.waited_seconds += sleep_for
                now = time.monotonic()
                self._prune(now)

        # Then the minimum gap between consecutive calls.
        if self._last is not None:
            gap = self.min_interval - (now - self._last)
            if gap > 0:
                log.debug("%s: rate limit, sleeping %.1fs", self.name, gap)
                time.sleep(gap)
                self.waited_seconds += gap

        stamp = time.monotonic()
        self._last = stamp
        self._window.append(stamp)
        self.calls += 1

    def shrink_budget(self, factor: float, floor: int = 20) -> int | None:
        """Permanently lower the hourly budget for this run, after a 429.

        A 429 means the budget was too generous. Guessing a new one up front is
        impossible, so the limiter learns downward: each throttle cuts the cap
        by `factor` for the rest of the run, never below `floor`.
        """
        if self.max_per_hour is None:
            return None
        new = max(floor, int(self.max_per_hour * factor))
        if new != self.max_per_hour:
            log.warning(
                "%s: hourly budget lowered %d -> %d for the rest of this run",
                self.name, self.max_per_hour, new,
            )
            self.max_per_hour = new
        return new

    def used_in_window(self) -> int:
        self._prune(time.monotonic())
        return len(self._window)

    def penalize(self, seconds: float, reason: str = "") -> None:
        """Push the next allowed call out, after a 429."""
        log.warning(
            "%s: backing off %.0fs%s",
            self.name,
            seconds,
            f" after {reason}" if reason else "",
        )
        time.sleep(seconds)
        self.waited_seconds += seconds
        self._last = time.monotonic()


class RateLimitedError(RuntimeError):
    """Raised when a venue kept answering 429 after every retry."""


class ThrottledError(RateLimitedError):
    """Raised on the FIRST 429 when a client is built with retry_throttle=False.

    For venues whose 429 is an IP-level penalty window rather than a per-request
    hiccup (Steam), retrying the same request is counter-productive: every
    retry lands inside the window and extends it. The caller should stop
    sending to the venue entirely for minutes, not seconds, then resume.
    """


class HttpError(RuntimeError):
    """Raised on a non-retryable HTTP failure."""


@dataclass
class Response:
    """What a client gets back: parsed JSON plus the provenance to record."""

    url: str
    status: int
    requested_at: datetime
    content: bytes
    json_data: Any = None
    attempts: int = 1
    # Lower-cased response headers. Venues that publish their quota in headers
    # (CSFloat: x-ratelimit-remaining) let a pass stop before the hard limit.
    headers: dict[str, str] = field(default_factory=dict)

    def header_int(self, name: str) -> int | None:
        raw = self.headers.get(name.lower())
        try:
            return int(raw) if raw is not None else None
        except ValueError:
            return None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


@dataclass
class HttpClient:
    """A rate-limited, retrying JSON client for one venue.

    Steam answers a rate-limited request with HTTP 429 and a bare `null` body,
    so the status is the only usable signal; an empty body on 200 is treated as
    a soft failure and retried too.
    """

    user_agent: str
    rate_limiter: RateLimiter
    timeout: float = 60.0
    max_retries: int = 5
    backoff_initial: float = 2.0
    backoff_factor: float = 2.0
    backoff_max: float = 300.0
    # False: a 429 (or Steam's null-body equivalent) raises ThrottledError at
    # once instead of being retried with back-off. 5xx are still retried.
    retry_throttle: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    session: requests.Session = field(default_factory=requests.Session)

    def __post_init__(self) -> None:
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                # Skinport rejects clients that do not advertise Brotli.
                "Accept-Encoding": "br, gzip, deflate",
                **self.headers,
            }
        )

    def get_json(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        allow_empty: bool = False,
        extra_headers: Mapping[str, str] | None = None,
    ) -> Response:
        """GET a JSON endpoint, honouring the rate limit and retrying politely."""
        delay = self.backoff_initial
        last_status = 0
        last_error: str | None = None

        venue = self.rate_limiter.name or "http"
        label = _describe(url, params)

        for attempt in range(1, self.max_retries + 1):
            self.rate_limiter.wait()
            requested_at = utcnow()
            log.debug(
                "%s: GET %s (attempt %d/%d)", venue, label, attempt, self.max_retries
            )
            started = time.monotonic()
            try:
                resp = self.session.get(
                    url,
                    params=dict(params or {}),
                    timeout=self.timeout,
                    headers=dict(extra_headers or {}),
                )
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                last_status = 0
                log.warning(
                    "%s: %s failed after %.1fs: %s",
                    venue,
                    label,
                    time.monotonic() - started,
                    last_error,
                )
            else:
                elapsed = time.monotonic() - started
                last_status = resp.status_code
                if resp.status_code in RETRY_STATUSES:
                    last_error = f"HTTP {resp.status_code}"
                    retry_after = _retry_after(resp)
                    log.info(
                        "%s: %s -> HTTP %d in %.1fs (attempt %d/%d)",
                        venue, label, resp.status_code, elapsed, attempt, self.max_retries,
                    )
                    if resp.status_code == 429 and not self.retry_throttle:
                        raise ThrottledError(f"{url} returned HTTP 429")
                    self.rate_limiter.penalize(
                        retry_after or min(delay, self.backoff_max), reason=last_error
                    )
                    delay = min(delay * self.backoff_factor, self.backoff_max)
                    continue
                if not resp.ok:
                    log.error(
                        "%s: %s -> HTTP %d in %.1fs", venue, label, resp.status_code, elapsed
                    )
                    raise HttpError(
                        f"{url} returned HTTP {resp.status_code}: {resp.text[:200]}"
                    )
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if data is None and not allow_empty:
                    # Steam's soft failure: 200 or 429 with a `null` body.
                    last_error = "empty JSON body"
                    log.info(
                        "%s: %s -> HTTP %d with empty body in %.1fs (attempt %d/%d)",
                        venue, label, resp.status_code, elapsed, attempt, self.max_retries,
                    )
                    if not self.retry_throttle:
                        raise ThrottledError(f"{url} returned an empty body (throttled)")
                    self.rate_limiter.penalize(
                        min(delay, self.backoff_max), reason=last_error
                    )
                    delay = min(delay * self.backoff_factor, self.backoff_max)
                    continue
                log.info(
                    "%s: %s -> HTTP %d, %s in %.1fs%s",
                    venue,
                    label,
                    resp.status_code,
                    _size(len(resp.content)),
                    elapsed,
                    f" (attempt {attempt})" if attempt > 1 else "",
                )
                return Response(
                    url=resp.url,
                    status=resp.status_code,
                    requested_at=requested_at,
                    content=resp.content,
                    json_data=data,
                    attempts=attempt,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                )

            sleep_for = min(delay, self.backoff_max)
            log.warning("%s: sleeping %.0fs before retry", venue, sleep_for)
            time.sleep(sleep_for)
            delay = min(delay * self.backoff_factor, self.backoff_max)

        log.error(
            "%s: giving up on %s after %d attempts (%s)",
            venue, label, self.max_retries, last_error or last_status,
        )
        raise RateLimitedError(
            f"gave up on {url} after {self.max_retries} attempts "
            f"(last: {last_error or last_status})"
        )


def _describe(url: str, params: Mapping[str, Any] | None) -> str:
    """A short label for a request: the path plus the one param that names it.

    Full URLs with every query parameter make the log unreadable. The item name
    is what tells a reader where a per-item pass has got to, so it is the only
    parameter shown.
    """
    path = url.split("://", 1)[-1]
    name = (params or {}).get("market_hash_name")
    return f"{path} [{name}]" if name else path


def _size(n_bytes: int) -> str:
    if n_bytes >= 1_000_000:
        return f"{n_bytes / 1_000_000:.1f} MB"
    if n_bytes >= 1_000:
        return f"{n_bytes / 1_000:.0f} kB"
    return f"{n_bytes} B"


def _retry_after(resp: requests.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def build_client(
    cfg: Any, venue: str, extra_headers: Mapping[str, str] | None = None
) -> HttpClient:
    """Construct a client for `venue` from config, with its own rate limiter."""
    http = cfg.http
    venue_cfg = cfg.venue_settings(venue)
    rpm = float(venue_cfg.get("requests_per_minute", 10))
    per_hour = venue_cfg.get("max_requests_per_hour")
    return HttpClient(
        user_agent=http["user_agent"],
        rate_limiter=RateLimiter(
            rpm, name=venue, max_per_hour=int(per_hour) if per_hour else None
        ),
        timeout=float(http.get("timeout_seconds", 60)),
        max_retries=int(http.get("max_retries", 5)),
        backoff_initial=float(http.get("backoff_initial_seconds", 2.0)),
        backoff_factor=float(http.get("backoff_factor", 2.0)),
        backoff_max=float(http.get("backoff_max_seconds", 300.0)),
        retry_throttle=bool(venue_cfg.get("retry_on_429", True)),
        headers=dict(extra_headers or {}),
    )


# ---- raw payload archive --------------------------------------------------

def archive_payload(
    raw_dir: Path, source: str, requested_at: datetime, content: bytes
) -> Path:
    """Write a payload to data/raw, gzipped, and return its path.

    Filenames carry the source and the UTC timestamp, so a pull is never
    overwritten and the history of what the API said is preserved.
    """
    day = requested_at.strftime("%Y-%m-%d")
    stamp = requested_at.strftime("%Y%m%dT%H%M%S")
    target_dir = raw_dir / source / day
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{source}_{stamp}.json.gz"
    suffix = 1
    while path.exists():
        path = target_dir / f"{source}_{stamp}_{suffix}.json.gz"
        suffix += 1
    with gzip.open(path, "wb") as fh:
        fh.write(content)
    return path


def read_payload(path: Path) -> Any:
    """Read back an archived payload, so parsers can be replayed offline."""
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


def iter_archived(raw_dir: Path, source: str) -> Iterator[Path]:
    """Every archived payload for a source, oldest first."""
    base = raw_dir / source
    if not base.exists():
        return
    yield from sorted(base.rglob("*.json.gz"))
