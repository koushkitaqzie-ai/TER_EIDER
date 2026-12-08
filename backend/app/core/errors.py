"""One error hierarchy. Every failure the API or a worker can produce carries a
stable machine code; the HTTP layer never invents one."""

from typing import Any


class DomainError(Exception):
    status_code: int = 422

    def __init__(self, *, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class AuthError(DomainError):
    status_code = 401

    def __init__(self, message: str = "Not authenticated") -> None:
        super().__init__(code="not_authenticated", message=message)


class ForbiddenError(DomainError):
    status_code = 403

    def __init__(self, message: str = "Forbidden") -> None:
        super().__init__(code="forbidden", message=message)


class NotFoundError(DomainError):
    status_code = 404

    def __init__(self, what: str) -> None:
        super().__init__(code="not_found", message=f"{what} not found")


class ConflictError(DomainError):
    status_code = 409


class EgressPolicyViolation(DomainError):
    """A request tried to leave the allow-list. Never retried, always logged at
    CRITICAL, and in the feed worker it kills the process."""

    status_code = 500

    def __init__(self, message: str) -> None:
        super().__init__(code="egress_policy_violation", message=message)


class ExchangeUnavailable(DomainError):
    status_code = 503

    def __init__(self, exchange: str, message: str) -> None:
        super().__init__(
            code="exchange_unavailable", message=f"{exchange}: {message}", detail={"exchange": exchange}
        )


class ExchangeResponseInvalid(DomainError):
    """The exchange answered, but the answer cannot be trusted. Never retried:
    retrying a malformed response just stores it later."""

    def __init__(self, exchange: str, message: str) -> None:
        super().__init__(
            code="exchange_response_invalid", message=f"{exchange}: {message}", detail={"exchange": exchange}
        )


class DataValidationError(DomainError):
    def __init__(self, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code="data_validation_error", message=message, detail=detail)


class StaleQuote(DomainError):
    def __init__(self, symbol: str, age_seconds: int, limit_seconds: int) -> None:
        super().__init__(
            code="stale_quote",
            message=f"quote for {symbol} is {age_seconds}s old, limit is {limit_seconds}s",
            detail={"symbol": symbol, "age_seconds": age_seconds},
        )


class RiskRejected(DomainError):
    def __init__(self, reject_code: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code=reject_code, message=f"refused by risk: {reject_code}", detail=detail)


class CycleBusy(DomainError):
    status_code = 409

    def __init__(self, plan_id: str, bar_ts: str) -> None:
        super().__init__(code="cycle_busy", message=f"plan {plan_id} is already deciding bar {bar_ts}")


class EnvironmentNotSupported(DomainError):
    def __init__(self, environment: str) -> None:
        super().__init__(
            code="environment_not_supported",
            message=f"environment {environment!r} is not implemented in this build",
        )
