"""Single-tenant workspace authentication. Foundry never receives the browser token."""

import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from time import time
from uuid import UUID

import jwt
from fastapi import HTTPException


@dataclass(frozen=True)
class User:
    owner: str
    roles: frozenset[str]
    expires: int
    groups: frozenset[str] = frozenset()
    name: str = ''


def display_name(claims):
    """For showing whose chat it is. Never used for access decisions."""
    name, login = (value.strip()[:120] if isinstance(value := claims.get(key), str) else ''
                   for key in ('name', 'preferred_username'))
    return f'{name} ({login})' if name and login and name != login else name or login


def signed_groups(claims):
    groups = claims.get("groups")
    names = claims.get("_claim_names", {})
    if (not isinstance(groups, list) or not all(isinstance(group, str) for group in groups)
            or "hasgroups" in claims or not isinstance(names, dict) or "groups" in names):
        return frozenset()
    try:
        return frozenset(str(UUID(group)) for group in groups if UUID(group).int)
    except ValueError:
        return frozenset()


current_user = ContextVar("workspace_user", default=None)
principal = ContextVar("workspace_principal", default=None)


def check_access():
    user = current_user.get()
    if user and user.expires <= time():
        raise HTTPException(401, "Sign in again to continue.")


def workspace_hostname(suffix, value):
    host = value.lower() if isinstance(value, str) else ""
    site = "fde-workspace-" + suffix
    if (not re.fullmatch(r"[a-z0-9]{13}", suffix) or any(len(label) > 63 for label in host.split("."))
            or not re.fullmatch(site + r"(?:-[a-z0-9]+\.[a-z0-9][a-z0-9-]*[a-z0-9])?\.azurewebsites\.net", host)
            or ".scm." in host):
        raise ValueError("Expected this installation's App Service workspace hostname.")
    return host


class Entra:
    def __init__(self, tenant, audience, client, host):
        self.tenant = str(UUID(tenant))
        self.audience = str(UUID(audience))
        self.client = str(UUID(client))
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
            raise ValueError("Specify the workspace host without a scheme or path.")
        self.host = host
        authority = f"https://login.microsoftonline.com/{self.tenant}"
        self.issuer = authority + "/v2.0"
        self.keys = jwt.PyJWKClient(authority + "/discovery/v2.0/keys", timeout=5)

    @classmethod
    def _configured(cls, *, host=None, **options):
        return cls(os.environ["FDE_ENTRA_TENANT_ID"], os.environ["FDE_ENTRA_API_ID"],
                   os.environ["FDE_ENTRA_CLIENT_ID"], os.environ["FDE_WORKSPACE_HOST"] if host is None else host, **options)

    @classmethod
    def from_env(cls):
        if os.getenv("FDE_ENABLE_KNOWLEDGE", "0") != "0":
            raise ValueError("Use the separate enterprise gateway for knowledge installations.")
        mode = os.getenv("FDE_AUTH_MODE", "local")
        if mode == "local" and not os.getenv("CONTAINER_APP_NAME"):
            return None
        if mode != "entra":
            raise ValueError("Remote workspaces require FDE_AUTH_MODE=entra.")
        return cls._configured()

    def authorized_roles(self, claims):
        if "Workspace.User" not in claims["roles"]:
            raise HTTPException(403, "Workspace access required.")
        return frozenset(claims["roles"])

    def verify(self, header):
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token or len(token) > 16384:
            raise HTTPException(401, "Microsoft sign-in required.")
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
                                options={"require": ["exp", "iat", "nbf", "oid", "tid", "azp", "scp", "ver"],
                                         "strict_aud": True})
            subject = claims["oid"]
            if not isinstance(subject, str) or not UUID(subject).int:
                raise HTTPException(403, "Workspace access required.")
            if (claims["tid"] != self.tenant or claims["azp"] != self.client or claims["ver"] != "2.0"
                    or not isinstance(claims["scp"], str) or "access_as_user" not in claims["scp"].split()
                    or not isinstance(claims.get("roles"), list) or not all(isinstance(role, str) for role in claims["roles"])):
                raise HTTPException(403, "Workspace access required.")
            owner = f"{self.tenant}:{self.audience}:{UUID(subject)}"
            return User(owner, self.authorized_roles(claims), int(claims["exp"]), signed_groups(claims), display_name(claims))
        except (jwt.PyJWTError, ValueError, TypeError, OSError):
            raise HTTPException(401, "Microsoft sign-in required.") from None


class EnterpriseEntra(Entra):
    ADMIN = "FDE.Admin"
    MANAGER = "FDE.KnowledgeManager"
    USER = "FDE.User"

    def __init__(self, tenant, audience, client, host, *, admin, admin_type):
        super().__init__(tenant, audience, client, host)
        self.admin = str(UUID(admin))
        self.admin_type = admin_type
        ids = {self.tenant, self.audience, self.client, self.admin}
        if admin_type not in ("User", "Group") or len(ids) != 4 or str(UUID(int=0)) in ids:
            raise ValueError("Invalid enterprise registration or administrator.")

    @classmethod
    def from_env(cls):
        if (os.getenv("FDE_ENABLE_KNOWLEDGE") != "1" or os.getenv("FDE_AUTH_MODE") != "entra"
                or os.getenv("FDE_TRACE_PUBLIC_TURNS") != "0"
                or os.getenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT") != "false"):
            raise ValueError("Enterprise sign-in requires a separate installation with content tracing off.")
        try:
            role = os.getenv("FDE_ENTERPRISE_ROLE")
            host = None
            if role in ("gateway", "worker"):
                assigned = os.getenv("WEBSITE_DEFAULT_HOSTNAME", os.getenv("WEBSITE_HOSTNAME"))
                value = assigned if role == "gateway" else os.environ["FDE_WORKSPACE_HOST"]
                host = workspace_hostname(os.environ["FDE_INSTALLATION_SUFFIX"], value)
                if os.getenv("FDE_WORKSPACE_HOST", host).lower() != host:
                    raise ValueError("Workspace host conflicts with App Service.")
            return cls._configured(host=host, admin=os.environ["FDE_INITIAL_ADMIN_ID"], admin_type=os.environ["FDE_INITIAL_ADMIN_TYPE"])
        except (KeyError, ValueError):
            raise ValueError("Configure enterprise tenant, API, client, host and administrator.") from None

    def authorized_roles(self, claims):
        roles = {self.USER, self.MANAGER}.intersection(claims["roles"])
        if self.ADMIN in claims["roles"]:
            if self.admin_type == "User":
                nominated = str(UUID(claims["oid"])) == self.admin
            else:
                nominated = self.admin in signed_groups(claims)
            if nominated:
                roles.add(self.ADMIN)
        if not roles:
            raise HTTPException(403, "An assigned FDE role is required.")
        return frozenset(roles)


def permissions(user, *, personal_sources=False):
    actions = set()
    if EnterpriseEntra.ADMIN in user.roles:
        actions.update(("configure_connectors", "compare_topics", "review_chats", "manage_skills"))
    if EnterpriseEntra.MANAGER in user.roles:
        actions.add("publish_shared")
    if EnterpriseEntra.USER in user.roles:
        actions.add("ask")
        if personal_sources is True:
            actions.add("add_personal")
    return actions


def require_action(action, *, personal_sources=False):
    check_access()
    user = current_user.get()
    if not user:
        raise HTTPException(401, "Microsoft sign-in required.")
    if action not in permissions(user, personal_sources=personal_sources):
        raise HTTPException(403, "This action requires an assigned FDE role.")
    return user