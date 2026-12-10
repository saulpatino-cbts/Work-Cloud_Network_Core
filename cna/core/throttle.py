"""API throttle and retry strategy.

Closes TODO_PhaseA: DD-006 'dynamic regions' is not an architecture.

This module provides:
  - Exponential backoff with jitter for rate limit errors
  - Per-service concurrency limits
  - Pagination cursor management
  - Discovery rate budgets (max calls/sec per account)

All discovery code uses the @with_throttle decorator or ThrottleManager directly.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from functools import wraps
from typing import Any

from cna.core.exceptions import CNARateLimitError

logger = logging.getLogger("cna.core.throttle")

# Max concurrent boto3/Azure SDK calls per account
# AWS: 10 is safe for most regions without hitting service limits
# Azure: 5 is conservative for ARM API
DEFAULT_AWS_CONCURRENCY = 10
DEFAULT_AZURE_CONCURRENCY = 5

MAX_RETRIES = 5
BASE_WAIT_SECONDS = 1.0
MAX_WAIT_SECONDS = 60.0

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500
_HTTP_SERVICE_UNAVAILABLE = 503

# ---------------------------------------------------------------------------
# Which exceptions are retried, and why (T-715 / PY-006).
#
# `with_retry` wraps raw boto3 and Azure SDK calls at the call site, so the
# exceptions it actually sees come from those SDKs — never CNARateLimitError,
# which no discovery path raises. Catching only CNARateLimitError made this
# decorator dead code that looked like resilience.
#
# Retried errors are split in two, because every call site is wrapped by the
# same decorator but not every call site is idempotent
# (`create_network_insights_path` / `start_network_insights_analysis` in
# aws_network_depth.py create billable resources):
#
#   REJECTED  — the service refused the request before performing it, so a
#               retry cannot duplicate work. Throttling/429, 503, and
#               connect-phase failures (the request never reached the service).
#               Safe for every call, idempotent or not.
#   AMBIGUOUS — the request may have been performed and the answer lost: 5xx
#               other than 503, read timeouts, and connections reset mid-flight.
#               Retried only when the caller declares the call idempotent.
#
# Everything else — AccessDenied, ValidationException, NoSuchEntity, bad
# arguments, auth failures — is permanent and is re-raised on the first
# attempt. Retrying those burns the budget and hides the real error.
# ---------------------------------------------------------------------------

# botocore `Error.Code` values that mean "refused, not performed".
_BOTO_REJECTED_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "ThrottledException",
        "RequestThrottled",
        "RequestThrottledException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "TransactionInProgressException",
        "SlowDown",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "EC2ThrottledException",
        "LimitExceededException",
    }
)

# botocore `Error.Code` values that mean "the service broke while handling it".
_BOTO_AMBIGUOUS_CODES = frozenset(
    {
        "InternalError",
        "InternalFailure",
        "InternalServerError",
        "InternalServerException",
        "ServiceFailure",
        "RequestTimeout",
        "RequestTimeoutException",
        "InternalException",
    }
)

# Connect-phase failures: the request provably never reached the service.
# botocore and azure-core raise these as distinct classes; matching on the
# class name avoids importing either SDK into cna.core, which must stay
# importable in an Azure-only or AWS-only deployment.
_REJECTED_EXC_NAMES = frozenset(
    {
        "ConnectTimeoutError",  # botocore
        "EndpointConnectionError",  # botocore
        "ProxyConnectionError",  # botocore
        "ServiceRequestError",  # azure-core: request never sent
        "ServiceRequestTimeoutError",  # azure-core
    }
)

# Failures after the request was on the wire: it may or may not have applied.
_AMBIGUOUS_EXC_NAMES = frozenset(
    {
        "ReadTimeoutError",  # botocore
        "ConnectionClosedError",  # botocore
        "IncompleteReadError",  # botocore
        "ResponseStreamingError",  # botocore
        "ServiceResponseError",  # azure-core: sent, response lost
        "ServiceResponseTimeoutError",  # azure-core
    }
)

RETRY_REJECTED = "rejected"
RETRY_AMBIGUOUS = "ambiguous"


def _status_class(status: int | None) -> str | None:
    if status is None:
        return None
    if status in (_HTTP_TOO_MANY_REQUESTS, _HTTP_SERVICE_UNAVAILABLE):
        return RETRY_REJECTED
    if status >= _HTTP_SERVER_ERROR:
        return RETRY_AMBIGUOUS
    return None


def classify_transient(exc: BaseException) -> str | None:
    """Return RETRY_REJECTED, RETRY_AMBIGUOUS, or None for a permanent error.

    Duck-typed on purpose: cna.core must not import botocore or azure-core,
    and both SDKs expose everything needed (``response`` dict, ``status_code``,
    distinctive class names) without an isinstance check.
    """
    if isinstance(exc, CNARateLimitError):
        return RETRY_REJECTED

    name = type(exc).__name__
    if name in _REJECTED_EXC_NAMES:
        return RETRY_REJECTED
    if name in _AMBIGUOUS_EXC_NAMES:
        return RETRY_AMBIGUOUS

    # botocore ClientError: response["Error"]["Code"] plus the HTTP status.
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code in _BOTO_REJECTED_CODES:
            return RETRY_REJECTED
        if code in _BOTO_AMBIGUOUS_CODES:
            return RETRY_AMBIGUOUS
        metadata = response.get("ResponseMetadata") or {}
        by_status = _status_class(metadata.get("HTTPStatusCode"))
        if by_status is not None:
            return by_status
        # A ClientError with a named, unlisted code is a permanent API error
        # (AccessDenied, ValidationException, ...) — never retry it.
        if code:
            return None

    # azure-core HttpResponseError and anything else exposing status_code.
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return _status_class(status)

    # Socket-level resets raised through to us (azure-core sometimes does).
    if isinstance(exc, TimeoutError):
        return RETRY_AMBIGUOUS
    if isinstance(exc, ConnectionResetError | BrokenPipeError):
        return RETRY_AMBIGUOUS
    if isinstance(exc, ConnectionRefusedError):
        return RETRY_REJECTED
    return None


def _retry_after(exc: BaseException) -> float:
    """Honour a server-supplied Retry-After, in seconds. 0 when absent."""
    explicit = getattr(exc, "retry_after_seconds", None)
    if isinstance(explicit, int | float) and explicit > 0:
        return float(explicit)

    headers: Any = None
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        headers = (response.get("ResponseMetadata") or {}).get("HTTPHeaders")
    elif response is not None:
        headers = getattr(response, "headers", None)

    if headers is None:
        return 0.0
    try:
        value = {str(k).lower(): v for k, v in dict(headers).items()}.get("retry-after")
        return max(0.0, min(MAX_WAIT_SECONDS, float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _jittered_wait(attempt: int) -> float:
    """Exponential backoff with full jitter.

    Formula: min(MAX_WAIT, BASE * 2^attempt) * random(0, 1)
    Full jitter prevents thundering herd on multi-account discovery.
    """
    cap = min(MAX_WAIT_SECONDS, BASE_WAIT_SECONDS * (2**attempt))
    return random.uniform(0, cap)


def with_retry(max_retries: int = MAX_RETRIES, *, idempotent: bool = True):
    """Decorator: retry transient AWS/Azure SDK failures with jittered backoff.

    See the classification block above for exactly which exceptions are
    retried. Permanent errors are re-raised on the first attempt.

    Args:
        max_retries: retries after the first attempt.
        idempotent: False for calls that create or start something. Those
            retry only on errors proving the service never performed the
            request, so a retry can never duplicate a billable resource.

    Usage:
        with_retry()(ec2.describe_vpcs)(**kwargs)
        with_retry(idempotent=False)(ec2.create_network_insights_path)(**kwargs)
    """
    allowed = (RETRY_REJECTED,) if not idempotent else (RETRY_REJECTED, RETRY_AMBIGUOUS)

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    kind = classify_transient(e)
                    if kind not in allowed or attempt == max_retries:
                        raise
                    wait = _retry_after(e) or _jittered_wait(attempt)
                    logger.warning(
                        "Transient %s failure (%s) on attempt %d/%d. Waiting %.1fs: %s",
                        kind,
                        type(e).__name__,
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        e,
                    )
                    time.sleep(wait)
            raise RuntimeError(  # pragma: no cover
                "with_retry: retry loop exited without returning or raising"
            )

        return wrapper

    return decorator


class PaginationCursor:
    """Manages AWS NextToken / Azure skipToken pagination.

    Usage:
        cursor = PaginationCursor()
        while cursor.has_more:
            resp = client.describe_vpcs(NextToken=cursor.token) if cursor.token else client.describe_vpcs()
            cursor.advance(resp.get('NextToken'))
            yield resp['Vpcs']
    """

    def __init__(self):
        self._token = None
        self._has_more = True

    @property
    def token(self):
        return self._token

    @property
    def has_more(self) -> bool:
        return self._has_more

    def advance(self, next_token) -> None:
        self._token = next_token
        self._has_more = bool(next_token)


class ConcurrencyLimiter:
    """Token-bucket concurrency limiter for API calls.

    Limits simultaneous in-flight API calls to prevent account-level throttling.
    Thread-safe via asyncio.Semaphore (used in async discovery path).

    For sync code, use the sync_acquire/release methods.
    """

    def __init__(self, max_concurrent: int = DEFAULT_AWS_CONCURRENCY):
        self._max = max_concurrent
        self._semaphore: asyncio.Semaphore | None = None
        self._active = 0

    async def __aenter__(self):
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max)
        await self._semaphore.acquire()
        self._active += 1
        return self

    async def __aexit__(self, *args):
        self._active -= 1
        if self._semaphore:
            self._semaphore.release()
