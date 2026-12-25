"""Authentication and authorization middleware for Akosha API.

Implements JWT verification, RBAC, and audit logging.

Wave 3 (W3): the ``AuditLogger.log`` method delegates the structured audit
payload to ``oneiric.actions.workflow.WorkflowAuditAction`` so the redaction
list (``secret`` / ``token`` / ``password`` / ``key``) and the timestamp shape
are identical to every other Bodai component.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from functools import lru_cache
from logging import getLogger
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from oneiric.actions.workflow import (
    WorkflowAuditAction,
    WorkflowAuditSettings,
)

logger = getLogger(__name__)


@lru_cache(maxsize=1)
def _audit_action() -> WorkflowAuditAction:
    """Return the process-wide audit action used by ``AuditLogger.log``.

    Channels the canonical ``workflow.audit`` envelope with Akosha's own
    channel tag so events surface cleanly in the cross-component audit feed.
    """

    return WorkflowAuditAction(
        settings=WorkflowAuditSettings(
            channel="akosha-audit",
            default_event="akosha.audit",
            redact_fields=[
                "secret",
                "token",
                "password",
                "key",
                "authorization",
                "api_key",
                "access_token",
                "refresh_token",
                "bearer",
                "cookie",
                "session_id",
                "csrf",
                "x-api-key",
                "x-auth-token",
                "x-csrf-token",
                "set-cookie",
            ],
        )
    )


security = HTTPBearer()


class AuthConfig:
    """Authentication configuration."""

    def __init__(
        self,
        auth_service_url: str = "http://localhost:8080/verify",
        jwks_url: str | None = None,
        required_claims: list[str] | None = None,
    ):
        self.auth_service_url = auth_service_url
        self.jwks_url = jwks_url
        self.required_claims = required_claims or ["sub", "email", "roles"]

    @classmethod
    def from_env(cls) -> AuthConfig:
        """Load configuration from environment variables."""
        import os

        return cls(
            auth_service_url=os.getenv("AKOSHA_AUTH_SERVICE_URL", "http://localhost:8080/verify"),
            jwks_url=os.getenv("AKOSHA_JWKS_URL"),
            required_claims=os.getenv("AKOSHA_REQUIRED_CLAIMS", "sub,email,roles").split(","),
        )


# Global auth config
auth_config = AuthConfig.from_env()


async def verify_token(
    credentials: HTTPAuthorizationCredentials = Security(security),  # noqa: B008
) -> Any:
    """Verify JWT token and return user claims.

    Args:
        credentials: HTTP Bearer token from Authorization header

    Returns:
        User claims dict with keys: sub, email, roles, etc.

    Raises:
        HTTPException: 401 if token is invalid
    """
    token = credentials.credentials

    try:
        # Option 1: Verify with auth service
        import aiohttp

        async with (
            aiohttp.ClientSession() as session,
            session.post(
                auth_config.auth_service_url,
                headers={"Authorization": f"Bearer {token}"},
                json={"token": token},
            ) as response,
        ):
            if response.status != 200:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid authentication token",
                )

            claims = await response.json()

        # Validate required claims are present
        for claim in auth_config.required_claims:
            if claim not in claims:
                logger.warning(f"Missing required claim: {claim}")
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Missing required claim: {claim}",
                )

        return claims

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Token verification failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token verification failed",
        ) from e


class Role:
    """User roles for RBAC."""

    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


def require_role(required_role: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Dependency that requires specific role.

    Use with FastAPI Depends:

        @app.post("/admin/settings")
        async def admin_settings(
            claims: dict = Depends(verify_token),
            _ = Depends(require_role(Role.ADMIN))
        ):
            ...

    This is a plain factory, not a coroutine: it awaits nothing, so
    declaring it ``async`` only produced an un-awaited coroutine object
    at the module-level call sites below.

    # req: REQ-GREENBASE-003
    """

    def dependency(claims: dict[str, Any] = Depends(verify_token)) -> dict[str, Any]:  # noqa: B008
        """Check if user has required role."""
        roles = claims.get("roles", [])
        role = required_role

        if role not in roles:
            logger.warning(
                f"User {claims.get('sub')} attempted to access {role} resource with roles: {roles}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires {role} role",
            )

        return claims

    return dependency


def _append_audit_line(log_file: str, line: str) -> None:
    """Append one JSONL audit line to ``log_file`` off the event loop."""
    with open(log_file, "a") as f:  # noqa: PTH123
        f.write(line)


class AuditLogger:
    """Audit logger for sensitive operations."""

    def __init__(self, log_file: str = "/var/log/akosha/audit.log"):
        self.log_file = log_file

    async def log(
        self,
        user_id: str,
        action: str,
        resource: str,
        result: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Log audit event.

        Args:
            user_id: User who performed the action
            action: Action performed (create, read, update, delete)
            resource: Resource affected (conversation_id, upload_id, etc.)
            result: Result (success, failure, error)
            details: Additional details

        Wave 3 (W3): the structured audit envelope is produced by
        ``WorkflowAuditAction`` so redaction and timestamp format match every
        other Bodai component. The JSONL sink still receives the canonical
        envelope so existing log consumers keep working.
        """
        audit_entry = await _audit_entry(
            user_id=user_id,
            action=action,
            resource=resource,
            result=result,
            details=details or {},
        )

        try:
            await asyncio.to_thread(
                _append_audit_line,
                self.log_file,
                json.dumps(audit_entry) + "\n",
            )
        except (OSError, TypeError, ValueError) as e:
            logger.error(f"Failed to write audit log: {e}")

        # Also log to application logger
        logger.info(
            f"AUDIT: {user_id} {action} {resource} - {result}",
            extra={"audit": audit_entry},
        )


async def _audit_entry(
    *,
    user_id: str,
    action: str,
    resource: str,
    result: str,
    details: dict[str, Any],
) -> dict[str, Any]:
    """Build the canonical audit envelope via ``WorkflowAuditAction``.

    Returns the kit's emitted record ready to serialize. The kit redacts any
    field whose key matches the configured ``redact_fields`` list (lowercase,
    case-sensitive exact match), so secrets inside ``details`` never reach
    the JSONL sink or structlog handler.

    Case sensitivity: ``WorkflowAuditAction._redact`` is case-sensitive, so
    keys are lowercased recursively before submission. This catches
    HTTP-header-cased variants (``Authorization``, ``Bearer``) that would
    otherwise slip past the lowercase redact list. The flat envelope's
    top-level keys (``user_id``/``action``/``resource``/``result``) stay
    canonical-case because they're set by the wrapper, not user input.

    The kit nests the call-site payload under ``details.details``; we extract
    the user-provided inner dict to preserve the historical flat envelope
    shape that downstream JSONL consumers expect.
    """
    record = await _audit_action().execute(
        {
            "event": action,
            "channel": "akosha-audit",
            "details": {
                "user_id": user_id,
                "resource": resource,
                "result": result,
                "details": _lowercase_keys(details),
            },
            "include_timestamp": True,
        }
    )
    sanitized = record["details"]
    return {
        "timestamp": record.get("timestamp", datetime.now(UTC).isoformat()),
        "user_id": user_id,
        "action": action,
        "resource": resource,
        "result": result,
        "details": sanitized.get("details", {}),
    }


def _lowercase_keys(value: Any) -> Any:
    """Recursively lowercase dict keys so case-sensitive redaction catches
    HTTP-header-cased variants (Authorization, Bearer, etc.).

    List items are walked; non-dict/list values pass through unchanged.
    """
    if isinstance(value, dict):
        return {k.lower(): _lowercase_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_lowercase_keys(item) for item in value]
    return value


# Global audit logger instance
audit_logger = AuditLogger()


def audit_log(_action: str, _resource_type: str) -> Callable[[dict[str, Any]], AuditLogger]:
    """Create FastAPI dependency for audit logging.

    Usage:
        @app.post("/ingest/upload")
        async def upload(
            request: Request,
            _claims: dict = Depends(verify_token),
            _audit = Depends(audit_log("ingest", "upload"))
        ):
            # ... upload logic
            return {"status": "success"}
    """

    def dependency(_claims: dict[str, Any] = Depends(verify_token)) -> AuditLogger:  # noqa: B008
        """Dependency that logs audit event on completion."""
        return audit_logger

    return dependency


class RBACMiddleware:
    """Role-based access control middleware for FastAPI."""

    def __init__(self) -> None:
        self.role_permissions = {
            Role.ADMIN: {
                "ingest:upload",
                "ingest:delete",
                "query:search",
                "admin:settings",
                "system:migrate",
                "user:manage",
            },
            Role.OPERATOR: {
                "ingest:upload",
                "query:search",
                "system:status",
            },
            Role.VIEWER: {
                "query:search",
                "system:status",
            },
        }

    def has_permission(self, role: str, permission: str) -> bool:
        """Check if role has permission.

        Args:
            role: User role
            permission: Permission string

        Returns:
            True if role has permission
        """
        role_perms: list[str] = list(self.role_permissions.get(role, []))
        return permission in role_perms

    async def check_permission(
        self,
        claims: dict[str, Any],
        permission: str,
    ) -> None:
        """Check if user has permission, raise if not.

        Args:
            claims: User claims from JWT
            permission: Required permission

        Raises:
            HTTPException: 403 if permission denied
        """
        roles = claims.get("roles", [Role.VIEWER])

        # Check each role
        has_permission = False
        for role in roles:
            if self.has_permission(role, permission):
                has_permission = True
                break

        if not has_permission:
            logger.warning(f"User {claims.get('sub')} attempted {permission} with roles: {roles}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {permission}",
            )


# Global RBAC middleware
rbac = RBACMiddleware()


def require_permission(permission: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """FastAPI dependency that requires specific permission.

    Usage:
        @app.post("/ingest/upload")
        async def upload(
            claims: dict = Depends(verify_token),
            _ = Depends(require_permission("ingest:upload"))
        ):
            ...

    Like ``require_role``, this is a plain factory: it awaits nothing, so
    the ``async`` spelling only produced an un-awaited coroutine object
    at the module-level call sites below.

    # req: REQ-GREENBASE-003
    """

    def dependency(claims: dict[str, Any] = Depends(verify_token)) -> dict[str, Any]:  # noqa: B008
        """Check permission and raise if denied."""
        # Note: Synchronously check permission since we can't await in a sync dep
        roles = claims.get("roles", [Role.VIEWER])
        has_permission = False
        for role in roles:
            if rbac.has_permission(role, permission):
                has_permission = True
                break
        if not has_permission:
            logger.warning(f"User {claims.get('sub')} attempted {permission} with roles: {roles}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {permission}",
            )
        return claims

    return dependency


# FastAPI security dependencies for common operations.
# These are the dependency callables themselves (``Depends(require_admin)``),
# not coroutines.
# req: REQ-GREENBASE-003
require_admin = require_role(Role.ADMIN)
require_operator = require_role(Role.OPERATOR)
require_viewer = require_role(Role.VIEWER)

# Common permission dependencies
require_ingest_upload = require_permission("ingest:upload")
require_query_search = require_permission("query:search")
require_system_migrate = require_permission("system:migrate")
require_user_manage = require_permission("user:manage")
