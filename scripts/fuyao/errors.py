"""Exception types for the fuyao provider.

Error-code policy comes from ``Financial-API-main/docs/api/README.md``:

* ``1xxx`` (missing / malformed / out-of-range / conflicting params) and
  ``2xxx`` (unauthenticated, no permission) are **caller bugs** — never retried.
* ``3xxx`` (unknown symbol, data not ready, capability unsupported) are treated
  as *missing data*, not failures.
* ``4001`` (rate limit) and ``5xxx`` (server / upstream) are retryable with
  bounded exponential backoff.
"""

from __future__ import annotations

# Codes that must never be retried: retrying a malformed request just burns quota.
NON_RETRYABLE_CODES = frozenset({1001, 1002, 1003, 1004, 2001, 2003, 2002, 2004})

# Codes that mean "no data for this query", not "the call failed".
MISSING_DATA_CODES = frozenset({3001, 3002, 3004, 4040})

# Codes worth retrying with backoff.
RETRYABLE_CODES = frozenset({4001, 5001, 5002, 5003})


class FuyaoError(RuntimeError):
    """Base class for every fuyao provider failure."""


class FuyaoApiError(FuyaoError):
    """Raised when the response envelope carries a non-zero business code."""

    def __init__(self, code: int, message: str, request_id: str | None = None,
                 path: str | None = None):
        self.code = code
        self.message = message
        self.request_id = request_id
        self.path = path
        # ``!r`` keeps a single-line server message unambiguous (it shows the
        # quotes and any stray whitespace). But our own multi-line messages —
        # the "key is not set" instructions — become an unreadable wall of
        # literal ``\n``, which is exactly the message a first-run user needs to
        # act on, so those are emitted verbatim.
        if "\n" in message:
            detail = f"code={code} message=\n{message}"
        else:
            detail = f"code={code} message={message!r}"
        if path:
            detail += f" path={path}"
        if request_id:
            detail += f" request_id={request_id}"
        super().__init__(detail)

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES


class FuyaoAuthError(FuyaoApiError):
    """Raised for 2001 / 2003 — the API key is absent, wrong, or unentitled.

    Kept separate so the CLI can print an actionable hint without leaking the
    key itself.
    """


class FuyaoDataUnavailable(FuyaoError):
    """Raised when fuyao has no capability behind a requested Tushare api_name.

    The provider normally converts this into an *empty DataFrame with the
    expected columns* rather than propagating it, so downstream sections render
    a「数据源不支持」placeholder instead of crashing. It is exposed for callers
    that would rather handle the gap explicitly.
    """

    def __init__(self, api_name: str, reason: str = ""):
        self.api_name = api_name
        self.reason = reason
        msg = f"fuyao has no equivalent for Tushare api '{api_name}'"
        if reason:
            msg += f": {reason}"
        super().__init__(msg)
