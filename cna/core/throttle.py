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
import math
import random
import time
from collections.abc import Callable, Mapping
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
# same decorator but not every call site is idempotent. Discovery creates
# nothing — `tests/unit/test_discovery_is_read_only.py` enforces that — but a
# read can still be billable and non-repeatable: `logs.start_query` in
# `aws_network_depth.FlowLogAnalyzer._summarize_cw` bills per GB scanned and
# keeps only the last query id, so a blind retry leaves a query running
# unobserved:
#
#   REJECTED  — the service refused the request before performing it, so a
#               retry cannot duplicate work. Only throttling (429 and the
#               Throttling* / RequestLimitExceeded family) and connect-phase
#               failures, where the request never reached the service, qualify.
#               Safe for every call, idempotent or not.
#   AMBIGUOUS — the request may have been performed and the answer lost: any
#               5xx, read timeouts, and connections reset mid-flight.
#               Retried only when the caller declares the call idempotent.
#
# 503 and SlowDown sit in AMBIGUOUS deliberately. They are emitted by front
# ends and load balancers, including on the response path after the origin has
# already acted, so they prove nothing about whether the work happened.
#
# Everything else — AccessDenied, ValidationException, NoSuchEntity, quota
# exhaustion, bad arguments, auth failures — is permanent and is re-raised on
# the first attempt. Retrying those burns the budget and hides the real error.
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
        "EC2ThrottledException",
    }
)
#: Public name for the throttle codes, so classifiers elsewhere (discovery's
#: region ``block_reason``, CORE #312) share this one list instead of a copy.
BOTO_THROTTLE_CODES = _BOTO_REJECTED_CODES

# botocore `Error.Code` values where the service may already have acted.
# `LimitExceededException` and `TransactionInProgressException` are absent on
# purpose: the first is usually a hard quota (permanent), the second means the
# service accepted the work.
_BOTO_AMBIGUOUS_CODES = frozenset(
    {
        "InternalError",
        "InternalFailure",
        "InternalServerError",
        "InternalServerException",
        "InternalException",
        "ServiceFailure",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "SlowDown",
        "RequestTimeout",
        "RequestTimeoutException",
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
    """429 proves the request was refused. Every 5xx, 503 included, does not."""
    if not isinstance(status, int):
        return None
    if status == _HTTP_TOO_MANY_REQUESTS:
        return RETRY_REJECTED
    if status >= _HTTP_SERVER_ERROR:
        return RETRY_AMBIGUOUS
    return None


def _classify(exc: BaseException) -> str | None:
    if isinstance(exc, CNARateLimitError):
        return RETRY_REJECTED

    name = type(exc).__name__
    if name in _REJECTED_EXC_NAMES:
        return RETRY_REJECTED
    if name in _AMBIGUOUS_EXC_NAMES:
        return RETRY_AMBIGUOUS

    # botocore ClientError: response["Error"]["Code"] plus the HTTP status.
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        code = error.get("Code") if isinstance(error, Mapping) else None
        if code in _BOTO_REJECTED_CODES:
            return RETRY_REJECTED
        if code in _BOTO_AMBIGUOUS_CODES:
            return RETRY_AMBIGUOUS
        metadata = response.get("ResponseMetadata")
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, Mapping) else None
        # 429 is definitional: whatever the service calls the error, the
        # request was rate limited and not performed. It therefore overrides
        # an unrecognised code, which keeps a newly-minted throttling code
        # working without a code-list update.
        if status == _HTTP_TOO_MANY_REQUESTS:
            return RETRY_REJECTED
        # Otherwise a named but unlisted code is a permanent API error
        # (AccessDenied, ValidationException, ...) even when the service
        # returned it with a 5xx: the code is more specific than the status.
        if code:
            return None
        return _status_class(status)

    # azure-core HttpResponseError and anything else exposing status_code.
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return _status_class(status)

    # Socket-level failures raised through to us (azure-core sometimes does).
    if isinstance(exc, ConnectionRefusedError):
        return RETRY_REJECTED
    if isinstance(
        exc, TimeoutError | ConnectionResetError | ConnectionAbortedError | BrokenPipeError
    ):
        return RETRY_AMBIGUOUS
    return None


def classify_transient(exc: BaseException) -> str | None:
    """Return RETRY_REJECTED, RETRY_AMBIGUOUS, or None for a permanent error.

    Duck-typed on purpose: cna.core must not import botocore or azure-core,
    and both SDKs expose everything needed (``response`` mapping,
    ``status_code``, distinctive class names) without an isinstance check.

    Never raises: a malformed exception object must surface as the original
    error, not as an AttributeError from inside the retry handler.
    """
    try:
        return _classify(exc)
    except Exception:  # pragma: no cover - defensive
        logger.debug("could not classify %s", type(exc).__name__, exc_info=True)
        return None


def _retry_after(exc: BaseException) -> float:
    """Honour a server-supplied Retry-After, in seconds. 0 when absent.

    A non-finite or unparseable value (including the RFC 9110 HTTP-date form)
    is ignored rather than clamped: `min(cap, nan)` returns the cap, which
    would hand a misbehaving service a free MAX_WAIT_SECONDS stall per attempt.
    """
    explicit = getattr(exc, "retry_after_seconds", None)
    if isinstance(explicit, int | float) and math.isfinite(explicit) and explicit > 0:
        return min(MAX_WAIT_SECONDS, float(explicit))

    headers: Any = None
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        metadata = response.get("ResponseMetadata")
        headers = metadata.get("HTTPHeaders") if isinstance(metadata, Mapping) else None
    elif response is not None:
        headers = getattr(response, "headers", None)

    if headers is None:
        return 0.0
    try:
        value = {str(k).lower(): v for k, v in dict(headers).items()}.get("retry-after")
        if value is None:
            # Absent header. Previously this fell through to float(None), whose
            # TypeError the handler below swallowed to reach the same 0.0 — the
            # stale mypy-style `# type: ignore[arg-type]` was papering over it.
            return 0.0
        seconds = float(value)
    except (AttributeError, TypeError, ValueError):
        return 0.0
    if not math.isfinite(seconds) or seconds <= 0:
        return 0.0
    return min(MAX_WAIT_SECONDS, seconds)


def _jittered_wait(attempt: int) -> float:
    """Exponential backoff with full jitter.

    Formula: min(MAX_WAIT, BASE * 2^attempt) * random(0, 1)
    Full jitter prevents thundering herd on multi-account discovery.
    """
    cap = min(MAX_WAIT_SECONDS, BASE_WAIT_SECONDS * (2**attempt))
    return random.uniform(0, cap)


def _wait_for(exc: BaseException, attempt: int) -> float:
    """How long to sleep before the next attempt.

    A server-supplied Retry-After is honoured, but never used bare: every
    throttled caller would then wake in lockstep and throttle the service
    again. DEFAULT_AWS_CONCURRENCY calls per account make that a real herd, so
    a little jitter is always added on top.
    """
    retry_after = _retry_after(exc)
    if retry_after <= 0:
        return _jittered_wait(attempt)
    spread = min(retry_after, BASE_WAIT_SECONDS)
    return min(MAX_WAIT_SECONDS, retry_after + random.uniform(0, spread))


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
        with_retry(idempotent=False)(logs.start_query)(**kwargs)
    """
    if max_retries < 0:
        raise ValueError(f"max_retries must be >= 0, got {max_retries}")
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
                    wait = _wait_for(e, attempt)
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
