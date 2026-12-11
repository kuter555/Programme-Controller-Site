"""Shared HTTP behaviour: throttling, and retries on transient failures."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)
RETRY_STATUS = {429, 500, 502, 503, 504}


class ThrottledClient:
    # Six retries back off for about two minutes in total, enough to ride out a DNS or network blip.
    def __init__(self, min_interval: float, headers: dict | None = None, retries: int = 6,
                 session=None, sleep=time.sleep, clock=time.monotonic):
        self.min_interval = min_interval
        self.retries = retries
        self.session = session or requests.Session()
        if headers:
            self.session.headers.update(headers)
        self.sleep = sleep
        self.clock = clock
        self._last = -float("inf")

    def _wait(self) -> None:
        delta = self.clock() - self._last
        if delta < self.min_interval:
            self.sleep(self.min_interval - delta)
        self._last = self.clock()

    def get_json(self, url: str, params: dict | None = None) -> dict:
        for attempt in range(self.retries + 1):
            self._wait()
            try:
                resp = self.session.get(url, params=params, timeout=30)
            except requests.RequestException as exc:
                if attempt == self.retries:
                    raise
                log.warning("request failed (%s), retrying", type(exc).__name__)
            else:
                if resp.status_code not in RETRY_STATUS:
                    resp.raise_for_status()
                    return resp.json()
                if attempt == self.retries:
                    resp.raise_for_status()
                log.warning("HTTP %s from %s, retrying", resp.status_code, url)
            self.sleep(2 ** (attempt + 1))
        raise RuntimeError("unreachable")
