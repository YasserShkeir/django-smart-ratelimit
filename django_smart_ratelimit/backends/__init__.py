"""
Backend management for rate limiting storage.

This module provides the backend selection and initialization logic.
"""

import inspect
import logging
from typing import Any, Dict, Optional

from django.core.exceptions import ImproperlyConfigured

from .base import BaseBackend
from .factory import BackendFactory

logger = logging.getLogger(__name__)

# Backend instance cache
_backend_instances: Dict[str, BaseBackend] = {}


def get_backend(backend_name: Optional[str] = None) -> BaseBackend:
    """
    Get the configured rate limiting backend.

    Args:
        backend_name: Specific backend to use, or None for default

    Returns:
        Configured backend instance (cached for reuse)
    """
    from django_smart_ratelimit.config import get_settings

    settings = get_settings()
    backend_name = _backend_name(backend_name)

    # Return cached instance if available
    if backend_name in _backend_instances:
        return _backend_instances[backend_name]

    # Create new instance based on backend name
    backend: BaseBackend
    kwargs = {}

    # Special handling for parameter-heavy backends
    if backend_name == "multi":
        kwargs = {
            "backends": settings.multi_backends,
            "fallback_strategy": settings.multi_backend_strategy,
            "health_check_interval": settings.health_check_interval,
        }
    elif backend_name == settings.backend_class and settings.backend_config:
        # RATELIMIT_BACKEND_CONFIG configures the backend RATELIMIT_BACKEND
        # names (it was documented but never passed on).
        kwargs = _constructor_kwargs(backend_name, settings.backend_config)

    try:
        backend = BackendFactory.create_backend(backend_name, **kwargs)

        # Validate dependency requirements
        if backend_name == "mongodb":
            from .mongodb import pymongo

            if pymongo is None:
                raise ImproperlyConfigured(
                    "MongoDB backend requires the pymongo package. "
                    "Install it with: pip install pymongo"
                )

    except (ImportError, AttributeError, ValueError, TypeError) as e:
        raise ImproperlyConfigured(f"Failed to initialize backend {backend_name}: {e}")

    # Cache the instance
    _backend_instances[backend_name] = backend
    return backend


def _constructor_kwargs(backend_name: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """Return the RATELIMIT_BACKEND_CONFIG keys to pass to the backend.

    A constructor that takes ``**kwargs`` (all built-in backends) gets every
    key and reads the ones it knows. For one with a fixed signature, keys it
    does not name are logged and left out rather than raising TypeError.
    """
    try:
        backend_class = BackendFactory.get_backend_class(backend_name)
        parameters = inspect.signature(backend_class.__init__).parameters.values()
    except (ImportError, AttributeError, ValueError, TypeError):
        return dict(config)  # create_backend reports a bad name itself
    if any(p.kind == p.VAR_KEYWORD for p in parameters):
        return dict(config)
    accepted = {
        p.name
        for p in parameters
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.name != "self"
    }
    ignored = sorted(set(config) - accepted)
    if ignored:
        logger.warning(
            "RATELIMIT_BACKEND_CONFIG keys not accepted by %s were ignored: %s",
            backend_class.__name__,
            ", ".join(ignored),
        )
    return {k: v for k, v in config.items() if k in accepted}


def get_async_backend(backend_name: Optional[str] = None) -> BaseBackend:
    """
    Get an async-compatible rate limiting backend.

    If backend is 'redis', returns AsyncRedisBackend.
    Otherwise returns the standard backend which has async wrapper methods.
    """
    from django_smart_ratelimit.config import get_settings

    settings = get_settings()

    if backend_name is None:
        backend_name = settings.backend_class

    if backend_name == "redis":
        # Force use of AsyncRedisBackend for redis
        return get_backend("async_redis")

    # For others, use standard backend (wrappers)
    return get_backend(backend_name)


def _backend_name(backend_name: Optional[str] = None) -> str:
    """The name ``get_backend(backend_name)`` builds and caches a backend under."""
    if backend_name is not None:
        return backend_name
    from django_smart_ratelimit.config import get_settings

    settings = get_settings()
    return "multi" if settings.multi_backends else settings.backend_class


def _get_cached_backend(backend_name: Optional[str] = None) -> Optional[BaseBackend]:
    """The backend ``get_backend`` has already built, or ``None``.

    Never builds one, so it does no I/O: async callers use it to skip a thread
    hop once the backend exists.
    """
    return _backend_instances.get(_backend_name(backend_name))


def clear_backend_cache() -> None:
    """Clear the backend instance cache. Useful for testing.

    Any cached backend that exposes a ``shutdown()`` method (e.g. the
    in-memory backend, which runs a background cleanup thread) has it called
    before the cache is cleared so resources such as daemon threads are not
    leaked when the cache is reconfigured.
    """
    for backend in list(_backend_instances.values()):
        shutdown = getattr(backend, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception as exc:
                # Best-effort cleanup: never let a shutdown failure prevent
                # the cache from being cleared.
                logger.debug("Backend shutdown during cache clear failed: %s", exc)
    _backend_instances.clear()


__all__ = ["get_backend", "get_async_backend", "BaseBackend", "clear_backend_cache"]
