"""The protection of a member whose value is a secret (see protected)."""

import inspect
from functools import lru_cache

from winslow.exceptions import MisconfigurationError

MASKED = "*****"

_MARK = "_winslow_protected"


def _getter(member):
    """The function behind a member. A property and a transient_property keep it
    in fget. A cached_property and a cache entry keep it in func."""
    if inspect.isfunction(member):
        return member
    getter = getattr(member, "fget", None) or getattr(member, "func", None)
    return getter if inspect.isfunction(getter) else None


def protected(member):
    """Hide the value of a member from every view and from the stored history.
    The task code reads the real value. The views show MASKED, and they do not
    run the getter.

    The decorator applies to a property, a cached_property, a transient_property
    and a cache entry. It can stand above or below the other decorator. A
    subclass that overrides the member keeps the protection.

    Example:

        class Publish(Task):
            @protected
            @property
            def api_headers(self):
                return {"Authorization": f"Token {read_token()}"}
    """
    getter = _getter(member)
    if getter is None:
        raise MisconfigurationError(
            f"@protected cannot protect a {type(member).__name__} - put it on a "
            f"property, a cached_property, a transient_property or a cache entry "
            f"that wraps a function."
        )
    setattr(getter, _MARK, True)
    return member


@lru_cache(maxsize=None)
def protected_names(klass):
    """The names of the protected members of a class. One protected definition
    in the MRO is sufficient, so an override cannot expose the value."""
    return frozenset(
        name
        for kls in klass.__mro__
        for name, val in vars(kls).items()
        if getattr(_getter(val), _MARK, False)
    )


def is_protected(obj, name):
    """True if the class of the object protects the member with this name."""
    return name in protected_names(type(obj))
