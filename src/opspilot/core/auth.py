"""Principals, RBAC access scopes and signed bearer tokens.

`AccessScope` is the only input the retrieval layer accepts for authorization. It is derived from the
principal's role in the tenant YAML, so every query is pre-filtered by (tenant, departments, clearance)
at the SQL layer. An empty scope matches nothing (fail closed).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import jwt

from opspilot.core.clock import utcnow
from opspilot.core.config import Permission, TenantConfig, TenantRegistry
from opspilot.core.errors import AuthenticationError, UnknownTenantError

_ALGORITHM = "HS256"
_ISSUER = "opspilot"


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    user_id: str
    role: str
    display_name: str
    departments: frozenset[str]
    clearance_rank: int
    permissions: frozenset[Permission]
    workflows: frozenset[str]

    def has(self, permission: Permission) -> bool:
        return permission in self.permissions

    def snapshot(self) -> dict[str, object]:
        return {
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "role": self.role,
            "departments": sorted(self.departments),
            "clearance_rank": self.clearance_rank,
        }


@dataclass(frozen=True)
class AccessScope:
    tenant_id: str
    departments: frozenset[str]
    max_clearance: int
    principal_id: str

    def permits(self, *, tenant_id: str, department: str, clearance_rank: int) -> bool:
        return (
            tenant_id == self.tenant_id
            and department in self.departments
            and clearance_rank <= self.max_clearance
        )


def principal_for(tenant: TenantConfig, user_id: str) -> Principal:
    """Resolve a principal from the *current* tenant config (revoking a user in YAML takes effect now)."""
    user = tenant.user(user_id)
    if user is None:
        raise AuthenticationError(f"unknown user {user_id!r} for tenant {tenant.tenant_id!r}")
    role = tenant.role(user.role)
    return Principal(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        role=role.name,
        display_name=user.display_name,
        departments=frozenset(role.departments),
        clearance_rank=tenant.clearance_rank(role.clearance),
        permissions=frozenset(role.permissions),
        workflows=frozenset(role.workflows),
    )


def scope_for(principal: Principal) -> AccessScope:
    return AccessScope(
        tenant_id=principal.tenant_id,
        departments=principal.departments,
        max_clearance=principal.clearance_rank,
        principal_id=principal.user_id,
    )


class TokenService:
    def __init__(self, secret: str, ttl_minutes: int) -> None:
        self._secret = secret
        self._ttl = timedelta(minutes=ttl_minutes)

    def issue(self, principal: Principal) -> str:
        now = utcnow()
        claims = {
            "iss": _ISSUER,
            "sub": principal.user_id,
            "tenant_id": principal.tenant_id,
            "role": principal.role,
            "iat": int(now.timestamp()),
            "exp": int((now + self._ttl).timestamp()),
        }
        return jwt.encode(claims, self._secret, algorithm=_ALGORITHM)

    def verify(self, token: str, registry: TenantRegistry) -> Principal:
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[_ALGORITHM],
                issuer=_ISSUER,
                options={"require": ["exp", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid token: {exc}") from exc
        try:
            tenant = registry.get(str(claims["tenant_id"]))
        except (KeyError, UnknownTenantError) as exc:
            raise AuthenticationError("token references an unknown tenant") from exc
        principal = principal_for(tenant, str(claims["sub"]))
        if principal.role != claims.get("role"):
            raise AuthenticationError("token role no longer matches tenant configuration")
        return principal
