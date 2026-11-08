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
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

# HTTP statuses worth retrying. 429 is rate limiting; 5xx is the server.
RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504, 520, 522, 524})


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RateLimiter:
    """Token-free fixed-interval limiter: sleeps so calls stay under a rate.

    One instance per venue, shared by every request to that venue, so a pass
    over thousands of items cannot burst past the limit.
    """

    def __init__(self, requests_per_minute: float, name: str = "") -> None:
        if requests_per_minute <= 0:
            raise ValueError(f"requests_per_minute must be positive, got {requests_per_minute}")
        self.name = name
        self.min_interval = 60.0 / float(requests_per_minute)
        self._last: float | None = None
        self.waited_seconds = 0.0
        self.calls = 0

    def wait(self) -> None:
        now = time.monotonic()
        if self._last is not None:
            gap = self.min_interval - (now - self._last)
            if gap > 0:
                time.sleep(gap)
                self.waited_seconds += gap
        self._last = time.monotonic()
        self.calls += 1

    def penalize(self, seconds: float) -> None:
        """Push the next allowed call out, after a 429."""
        time.sleep(seconds)
        self.waited_seconds += seconds
        self._last = time.monotonic()


class RateLimitedError(RuntimeError):
    """Raised when a venue kept answering 429 after every retry."""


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

        for attempt in range(1, self.max_retries + 1):
            self.rate_limiter.wait()
            requested_at = utcnow()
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
            else:
                last_status = resp.status_code
                if resp.status_code in RETRY_STATUSES:
                    last_error = f"HTTP {resp.status_code}"
                    retry_after = _retry_after(resp)
                    self.rate_limiter.penalize(retry_after or min(delay, self.backoff_max))
                    delay = min(delay * self.backoff_factor, self.backoff_max)
                    continue
                if not resp.ok:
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
                    self.rate_limiter.penalize(min(delay, self.backoff_max))
                    delay = min(delay * self.backoff_factor, self.backoff_max)
                    continue
                return Response(
                    url=resp.url,
                    status=resp.status_code,
                    requested_at=requested_at,
                    content=resp.content,
                    json_data=data,
                    attempts=attempt,
                )

            time.sleep(min(delay, self.backoff_max))
            delay = min(delay * self.backoff_factor, self.backoff_max)

        raise RateLimitedError(
            f"gave up on {url} after {self.max_retries} attempts "
            f"(last: {last_error or last_status})"
        )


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
    return HttpClient(
        user_agent=http["user_agent"],
        rate_limiter=RateLimiter(rpm, name=venue),
        timeout=float(http.get("timeout_seconds", 60)),
        max_retries=int(http.get("max_retries", 5)),
        backoff_initial=float(http.get("backoff_initial_seconds", 2.0)),
        backoff_factor=float(http.get("backoff_factor", 2.0)),
        backoff_max=float(http.get("backoff_max_seconds", 300.0)),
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
