from __future__ import annotations

import logging
import random
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class BlockedOrFetchError(RuntimeError):
    """Raised when an upstream endpoint fails, times out, or returns an unexpected block page."""

    def __init__(self, message: str, url: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code


class PoliteHttpClient:
    """Rate-limited HTTP client enforcing >= 3s interval and exponential backoff retries."""

    def __init__(
        self,
        min_interval_sec: float = 3.0,
        jitter_sec: float = 0.5,
        max_retries: int = 4,
        base_backoff_sec: float = 4.0,
        timeout_sec: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        if min_interval_sec < 3.0:
            raise ValueError("min_interval_sec must be >= 3.0 to respect exchange rate limits")
        self.min_interval_sec = min_interval_sec
        self.jitter_sec = jitter_sec
        self.max_retries = max_retries
        self.base_backoff_sec = base_backoff_sec
        self.timeout_sec = timeout_sec
        self._last_request_monotonic: float | None = None
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            }
        )

    def _wait_rate_limit(self) -> None:
        if self._last_request_monotonic is None:
            return
        elapsed = time.monotonic() - self._last_request_monotonic
        target = self.min_interval_sec + (random.uniform(0.0, self.jitter_sec) if self.jitter_sec > 0 else 0.0)
        if elapsed < target:
            time.sleep(target - elapsed)

    def _request_once(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        self._wait_rate_limit()
        self._last_request_monotonic = time.monotonic()
        return self._session.get(url, params=params, headers=headers, timeout=self.timeout_sec)

    def get_json(self, url: str, params: dict[str, Any] | None = None, encoding: str | None = None) -> Any:
        """Fetch JSON payload with rate-limiting, HTML block detection, and exponential backoff."""
        last_error: Exception | None = None
        last_status: int | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._request_once(url, params=params, headers={"Accept": "application/json"})
                last_status = resp.status_code
                if resp.status_code in (403, 429) or resp.status_code >= 500:
                    raise BlockedOrFetchError(
                        f"HTTP {resp.status_code} from {url}",
                        url=url,
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
                if encoding:
                    resp.encoding = encoding
                text = resp.text.lstrip()
                if text.startswith("<"):
                    raise BlockedOrFetchError(
                        f"Expected JSON but received HTML/XML block page from {url}",
                        url=url,
                        status_code=resp.status_code,
                    )
                return resp.json()
            except (requests.RequestException, ValueError, BlockedOrFetchError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                delay = self.base_backoff_sec * (2 ** attempt) + random.uniform(0.0, 1.0)
                logger.warning("Retry %d/%d for %s after %.1fs (%s)", attempt + 1, self.max_retries, url, delay, exc)
                time.sleep(delay)

        raise BlockedOrFetchError(
            f"Failed to fetch JSON from {url} after {self.max_retries + 1} attempts: {last_error}",
            url=url,
            status_code=last_status,
        )

    def get_text(self, url: str, params: dict[str, Any] | None = None, encoding: str = "utf-8") -> str:
        """Fetch text/HTML payload with rate-limiting and exponential backoff."""
        last_error: Exception | None = None
        last_status: int | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._request_once(url, params=params)
                last_status = resp.status_code
                if resp.status_code in (403, 429) or resp.status_code >= 500:
                    raise BlockedOrFetchError(
                        f"HTTP {resp.status_code} from {url}",
                        url=url,
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
                resp.encoding = encoding
                return resp.text
            except (requests.RequestException, BlockedOrFetchError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                delay = self.base_backoff_sec * (2 ** attempt) + random.uniform(0.0, 1.0)
                logger.warning("Retry %d/%d for %s after %.1fs (%s)", attempt + 1, self.max_retries, url, delay, exc)
                time.sleep(delay)

        raise BlockedOrFetchError(
            f"Failed to fetch text from {url} after {self.max_retries + 1} attempts: {last_error}",
            url=url,
            status_code=last_status,
        )
