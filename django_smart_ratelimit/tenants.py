"""Multi-tenant rate limiting.

Extracts a tenant identifier from a request (header, subdomain, JWT claim, or the
authenticated user), exposes a ``tenant_key`` key function, and resolves a
per-tenant rate from the optional :class:`TenantQuota` model. Designed to compose
with django-tenants (which sets ``request.tenant``) but does not require it.
"""

import ipaddress
from typing import Any, Optional


def extract_tenant(request: Any) -> Optional[str]:
    """Extract a tenant id from a request.

    Resolution order: ``request.tenant`` (django-tenants) -> the authenticated
    user's ``tenant_id`` attribute -> ``X-Tenant-ID`` header -> the first
    subdomain of the validated host (``request.get_host()``, so it obeys
    ``ALLOWED_HOSTS``; an IP address is not a subdomain). Returns ``None`` if
    nothing matches.

    The user's tenant used to come after the client-supplied header, so an
    authenticated user could name another tenant in ``X-Tenant-ID`` and spend
    that tenant's quota, or escape their own.
    """
    # django-tenants sets request.tenant (a model instance); use its schema/name.
    tenant_obj = getattr(request, "tenant", None)
    if tenant_obj is not None:
        return str(
            getattr(tenant_obj, "schema_name", None)
            or getattr(tenant_obj, "pk", None)
            or tenant_obj
        )

    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        tenant_id = getattr(user, "tenant_id", None)
        if tenant_id:
            return str(tenant_id)

    headers = getattr(request, "headers", None)
    if headers is not None:
        header_value = headers.get("X-Tenant-ID")
        if header_value:
            return header_value

    return _subdomain(request)


def _subdomain(request: Any) -> Optional[str]:
    """First label of the request's host (``sub.domain.tld``), or ``None``.

    A Django request's host comes from ``get_host()``, which applies
    ``ALLOWED_HOSTS`` (the raw Host header used to be read directly). An IP
    address is not a subdomain: ``10.0.0.1`` used to become tenant ``"10"``.
    """
    if hasattr(request, "get_host"):
        try:
            host = request.get_host()
        except Exception:  # DisallowedHost: not a host this site serves
            return None
    else:  # not a Django request: read the Host header as before
        headers = getattr(request, "headers", None)
        host = (headers.get("Host", "") if headers is not None else "") or ""
        if not host and hasattr(request, "META"):
            host = request.META.get("HTTP_HOST", "")
    if not isinstance(host, str) or not host:
        return None
    if host.startswith("["):  # [IPv6]:port
        domain = host[1:].split("]", 1)[0]
    else:
        domain = host.split(":", 1)[0]  # strip port (case kept, as before)
    try:
        ipaddress.ip_address(domain)
        return None
    except ValueError:
        pass
    parts = domain.split(".")
    if len(parts) >= 3:  # sub.domain.tld -> "sub"
        return parts[0]
    return None


def tenant_key(request: Any, *args: Any, **kwargs: Any) -> str:
    """Key function: bucket a request by its tenant (``tenant:<id>``)."""
    return f"tenant:{extract_tenant(request) or 'default'}"


def get_tenant_quota(tenant_id: Optional[str]) -> Optional[str]:
    """Return the active per-tenant rate for ``tenant_id``, or ``None``."""
    if not tenant_id:
        return None

    from .models import TenantQuota

    try:
        quota = TenantQuota.objects.get(tenant_id=tenant_id, is_active=True)
    except TenantQuota.DoesNotExist:
        return None
    return quota.rate


def resolve_tenant_rate(request: Any, default_rate: str) -> str:
    """Return the request's tenant quota rate, else ``default_rate``."""
    rate = get_tenant_quota(extract_tenant(request))
    return rate if rate is not None else default_rate
