"""Custom exception hierarchy for superset_api."""

from __future__ import annotations

from typing import Any


class SupersetError(Exception):
    """Base exception for all superset_api errors."""


class SupersetAuthError(SupersetError):
    """Raised when authentication, token refresh, or CSRF retrieval fails."""


class SupersetAPIError(SupersetError):
    """Raised when the Superset REST API returns an error HTTP response."""

    def __init__(
        self,
        status_code: int,
        message: str,
        response_body: Any = None,
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.response_body = response_body
        super().__init__(f"Superset API error {status_code}: {message}")


class SupersetNotFoundError(SupersetAPIError):
    """Raised when a requested Superset resource cannot be found (HTTP 404)."""


class SQLParseError(SupersetError):
    """Raised when Postgres SQL cannot be parsed in strict mode."""


class AssetPromotionError(SupersetError):
    """Raised when exporting, rewriting, or importing Superset bundles fails."""
