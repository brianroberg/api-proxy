"""Shared Pydantic models for API responses."""

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Health check response."""

    status: str = "ok"
    version: str = "0.1.1"
    # How many Gmail label ids are protected (PROTECTED_LABEL_IDS). A count,
    # not the ids: this endpoint needs no authentication. 0 when the setting
    # is unset, and also when its only entries are unusable.
    protected_labels: int = 0
    # True when the setting has an entry that is not a label id. Every request
    # that adds a label is then refused until it is fixed (see the startup log).
    protected_labels_misconfigured: bool = False


class ErrorResponse(BaseModel):
    """Error response model."""

    error: str
    message: str

    @classmethod
    def proxy_error(cls, message: str) -> "ErrorResponse":
        """Create a proxy-originated error response."""
        return cls(error="proxy_error", message=message)

    @classmethod
    def auth_error(cls, message: str) -> "ErrorResponse":
        """Create an authentication error response."""
        return cls(error="auth_error", message=message)

    @classmethod
    def forbidden_error(cls, message: str) -> "ErrorResponse":
        """Create a forbidden operation error response."""
        return cls(error="forbidden", message=message)

    @classmethod
    def backend_error(cls, message: str) -> "ErrorResponse":
        """Create a backend-originated error response."""
        return cls(error="backend_error", message=message)
