"""Gradium API keys: an ordered failover list.

``GRADIUM_API_KEY`` holds one key, or several separated by commas. Every call
starts with the first key that is not resting. When Gradium's answer says the
key itself cannot serve — refused or revoked, out of credit, or every
concurrent session of its plan already taken — the same request is sent at
once with the next key, and the refused key rests: :data:`KEY_REST_SECONDS`
for a key problem, :data:`FULL_REST_SECONDS` for a full plan. A resting key
is still tried, last, when the others fail too. Answers about the request
itself (bad audio, a server error) are returned as they are, without trying
another key.

Speech-to-text (:mod:`scriber.transcription.providers`) and read-aloud
(:mod:`scriber.bot.speech`) both send their requests through :func:`post`.
Keys never appear in logs: they are named by their position in the list.
"""

from __future__ import annotations

import logging
import re
import time

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.gradium.ai/api"
#: How long a refused, revoked or empty key is tried last, in seconds.
KEY_REST_SECONDS = 600.0
#: How long a key whose plan has no free session is tried last, in seconds.
FULL_REST_SECONDS = 20.0

# Gradium reports refusals as HTTP 500 "error from server <code>: <reason>"
# (1008 = policy) or, on its sockets, {"message": "Concurrency limit exceeded:
# 5 active sessions", "code": 1008}.
_FULL = re.compile(
    r"concurren|simultaneous|too many (sessions|connections|streams|requests)"
    r"|max(imum)?\b.{0,30}\b(sessions|connections|streams)|(sessions?|connections?) limit",
    re.IGNORECASE,
)
_KEY = re.compile(
    r"credit|insufficient|balance|no (active )?subscription|quota|upgrade your plan"
    r"|api key|token|unauthori[sz]ed|authenticat|revoked|expired",
    re.IGNORECASE,
)

#: Key -> monotonic time until which it is tried last.
_resting: dict[str, float] = {}


def api_keys(value: str) -> list[str]:
    """The keys of a ``GRADIUM_API_KEY`` value, in order."""
    return [key.strip() for key in value.split(",") if key.strip()]


def key_problem(response: httpx.Response) -> str | None:
    """What an answer says about the key that made the request.

    ``"full"``: its plan has no free session (or it is rate limited);
    ``"key"``: it cannot serve (refused, revoked, out of credit, plan limit);
    ``None``: a success, or a failure of the request itself.
    """
    status = response.status_code
    if status < 400:
        return None
    text = response.text
    if status == 429 or _FULL.search(text):
        return "full"
    if status in (401, 402, 403):
        return "key"
    if "error from server 1008" in text and _KEY.search(text):
        return "key"
    return None


async def post(
    client: httpx.AsyncClient,
    api_key: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> httpx.Response:
    """POST with the first usable key of ``api_key``, the next ones as failover.

    Returns the first answer that is not a key problem, or the last key's
    answer when every key failed (check it with :func:`key_problem`). Network
    errors propagate.
    """
    keys = api_keys(api_key)
    if not keys:
        raise ValueError("No Gradium API key is configured.")
    now = time.monotonic()
    order = sorted(range(len(keys)), key=lambda i: (_resting.get(keys[i], 0.0) > now, i))
    response: httpx.Response | None = None
    for attempt, index in enumerate(order):
        key = keys[index]
        response = await client.post(url, headers={**(headers or {}), "x-api-key": key}, **kwargs)
        problem = key_problem(response)
        if problem is None:
            if response.status_code < 400:
                _resting.pop(key, None)
            return response
        rest = FULL_REST_SECONDS if problem == "full" else KEY_REST_SECONDS
        _resting[key] = time.monotonic() + rest
        if attempt + 1 < len(order):
            log.warning(
                "Gradium key %d of %d %s (HTTP %d); trying key %d.",
                index + 1,
                len(keys),
                "has no free session" if problem == "full" else "was refused",
                response.status_code,
                order[attempt + 1] + 1,
            )
    assert response is not None
    return response
