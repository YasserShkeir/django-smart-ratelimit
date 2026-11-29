"""Helpers for deprecating public names ahead of their removal in 5.0.

Deprecated names keep working until then. They warn when they are *used*
(called, instantiated, or read for module constants), never at import time:
the package root re-exports some of them, and its pytest plugin imports the
package into every downstream test run.
"""

import contextvars
import functools
import warnings
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, TypeVar

REMOVAL_VERSION = "5.0"

_T = TypeVar("_T")

# Set while deprecated code builds other deprecated objects, so one call warns
# once. A context variable, unlike warnings.catch_warnings(), is safe across
# threads and coroutines.
_suppressed: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "django_smart_ratelimit_deprecation_suppressed", default=False
)


@contextmanager
def suppressed() -> Iterator[None]:
    """Silence deprecation warnings raised by this package inside the block."""
    token = _suppressed.set(True)
    try:
        yield
    finally:
        _suppressed.reset(token)


def warn_deprecated(name: str, replacement: Optional[str] = None) -> None:
    """Emit the DeprecationWarning for ``name``, pointing at the caller's code."""
    if _suppressed.get():
        return
    message = (
        f"{name} is deprecated and will be removed in django-smart-ratelimit "
        f"{REMOVAL_VERSION}."
    )
    if replacement:
        message += f" {replacement}"
    # stacklevel 3: warn_deprecated <- the wrapper <- the user's call.
    warnings.warn(message, DeprecationWarning, stacklevel=3)


def deprecated(
    replacement: Optional[str] = None, name: Optional[str] = None
) -> Callable[[_T], _T]:
    """Mark a function, method or class as deprecated.

    A function or method warns on every call. A class warns when it (or a
    subclass) is instantiated, and each of its static and class methods warns
    when called; ``isinstance`` and subclassing keep working.
    """

    def wrap(obj: Any) -> Any:
        label = name or f"{obj.__module__}.{obj.__qualname__}"
        if isinstance(obj, type):
            cls: type = obj
            # A class without its own __init__ (a mixin, say) must keep
            # delegating along the MRO, not to the first __init__ found now.
            own_init = cls.__dict__.get("__init__")

            def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
                warn_deprecated(label, replacement)
                if own_init is not None:
                    own_init(self, *args, **kwargs)
                else:
                    # mypy cannot see that cls is the class being defined.
                    super(cls, self).__init__(*args, **kwargs)  # type: ignore[arg-type]

            if own_init is not None:
                functools.update_wrapper(__init__, own_init)
            cls.__init__ = __init__  # type: ignore[misc]
            for attr, value in list(vars(obj).items()):
                if isinstance(value, (staticmethod, classmethod)):
                    method_label = f"{label}.{attr}"
                    setattr(
                        obj,
                        attr,
                        type(value)(
                            _warning_wrapper(value.__func__, method_label, replacement)
                        ),
                    )
            return obj

        return _warning_wrapper(obj, label, replacement)

    return wrap


def _warning_wrapper(
    func: Callable[..., Any], label: str, replacement: Optional[str] = None
) -> Callable[..., Any]:
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        warn_deprecated(label, replacement)
        return func(*args, **kwargs)

    return wrapper


def deprecated_module_attributes(
    module_name: str, values: Dict[str, Any], replacement: Optional[str] = None
) -> Callable[[str], Any]:
    """Build a module ``__getattr__`` that serves removed constants with a warning."""

    def __getattr__(attr: str) -> Any:
        if attr in values:
            warn_deprecated(f"{module_name}.{attr}", replacement)
            return values[attr]
        raise AttributeError(f"module {module_name!r} has no attribute {attr!r}")

    return __getattr__
