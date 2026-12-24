#!/usr/bin/env python3
# File: src/crossref_local/_core/crossref_api.py
"""One polite, patient request at a time to the CrossRef REST API.

CrossRef slows down or refuses a client that asks too fast: HTTP 429, a 5xx, or
an HTML page where JSON was expected. Such answers are waited out, for as long
as ``Retry-After`` says or twice as long each time, and after a bounded number
of tries the run stops with the reason.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any

__all__ = ["CONTACT_ENV", "CrossrefApi", "CrossrefApiError"]

API_URL = "https://api.crossref.org/works"

#: CrossRef serves clients that name a contact address from a faster pool.
#: Optional, and never set by this package.
CONTACT_ENV = "CROSSREF_LOCAL_CONTACT_EMAIL"

_TIMEOUT = 120
_FIRST_WAIT = 5.0
_LONGEST_WAIT = 300.0
#: A server that asks for more patience than this gets its request tomorrow.
_LONGEST_RETRY_AFTER = 3_600.0


class CrossrefApiError(RuntimeError):
    """CrossRef did not give a usable answer. ``status`` is None or the HTTP code."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _retry_after(value: str | None) -> float | None:
    """Seconds asked for by a Retry-After header: a number, or a date."""
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


class CrossrefApi:
    """Sequential access to ``/works``.

    Args:
        pause: Seconds between the end of one request and the next.
        tries: Attempts for one request before the run stops.
        contact: Address to name in requests (default: ``CROSSREF_LOCAL_CONTACT_EMAIL``).
        first_wait: Seconds to wait after a first failure; doubles each time.
    """

    def __init__(
        self,
        *,
        pause: float = 1.0,
        tries: int = 8,
        contact: str | None = None,
        url: str = API_URL,
        first_wait: float = _FIRST_WAIT,
        say: Callable[[str], None] | None = None,
    ):
        self.pause = pause
        self.tries = tries
        self.contact = contact or os.environ.get(CONTACT_ENV) or None
        self.url = url
        self.first_wait = first_wait
        self.say = say or (lambda _line: None)
        self._last = 0.0

    def message(self, **params: Any) -> dict[str, Any]:
        """The ``message`` object of one ``/works`` request."""
        if self.contact:
            params["mailto"] = self.contact
        url = f"{self.url}?{urllib.parse.urlencode(params)}"
        wait = self.first_wait
        for attempt in range(1, self.tries + 1):
            time.sleep(max(self._last + self.pause - time.monotonic(), 0.0))
            try:
                return self._ask(url)
            except urllib.error.HTTPError as exc:
                reason, asked = f"HTTP {exc.code}", exc.headers.get("Retry-After")
                status = exc.code
                exc.close()
                if status != 429 and status < 500:
                    raise CrossrefApiError(
                        f"CrossRef refused the request: {reason}.", status
                    ) from None
            except (OSError, HTTPException, ValueError) as exc:
                reason, asked = f"{type(exc).__name__}: {exc}", None
                status = None
            finally:
                self._last = time.monotonic()
            pause = _retry_after(asked)
            if pause is not None and pause > _LONGEST_RETRY_AFTER:
                raise CrossrefApiError(
                    f"CrossRef asks to wait {pause:,.0f} s ({reason}). Run again "
                    "after that.",
                    status,
                )
            if attempt < self.tries:
                pause = wait if pause is None else pause
                self.say(
                    f"CrossRef: {reason}; try {attempt} of {self.tries}, "
                    f"next in {pause:,.0f} s"
                )
                time.sleep(pause)
                wait = min(wait * 2, _LONGEST_WAIT)
        raise CrossrefApiError(
            f"CrossRef gave no usable answer in {self.tries} tries; the last was "
            f"{reason}. Nothing incomplete was kept as complete; run again later.",
            status,
        )

    def _ask(self, url: str) -> dict[str, Any]:
        agent = "crossref-local"
        if self.contact:
            agent += f" (mailto:{self.contact})"
        request = urllib.request.Request(url, headers={"User-Agent": agent})
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            body = response.read()
        try:
            message = json.loads(body)["message"]
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"no JSON answer: {body[:60]!r}") from None
        if not isinstance(message, dict):
            raise ValueError("the answer has no message object")
        return message


# EOF
