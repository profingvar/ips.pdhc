"""One reader for this service's own prefixed environment variables (#1017).

ips.pdhc was renamed eps.pdhc (epic #1015). Its own settings used to be
named ``IPS_<NAME>``; the name is ``EPS_<NAME>``. The ``IPS_<NAME>`` fallback
was REMOVED in phase 4 (#1028, 2026-12-04): the running container carried no
``IPS_*`` variable at all. Now:

    EPS_<NAME>  when it is set and non-empty;
    otherwise   -> ``default``, which is whatever the setting defaulted to
                   before #1017. Nothing here invents a value.

An EMPTY string counts as unset. An ``IPS_<NAME>`` variable is never read.

Only the environment VARIABLE names change. The Flask config keys stay
``IPS_<NAME>`` (tests and call sites read those), and stored data values are
untouched.
"""
from __future__ import annotations

import os

NEW_PREFIX = "EPS_"

_TRUE = frozenset({"1", "true", "yes", "on"})


def env_value(name: str, default: str | None = None) -> str | None:
    """``EPS_<name>`` when non-empty, else ``default``."""
    val = os.environ.get(NEW_PREFIX + name)
    if val is not None and val.strip() != "":
        return val
    return default


def env_flag(name: str) -> bool:
    """A boolean setting. Unset or empty is False."""
    val = env_value(name)
    return val is not None and val.strip().lower() in _TRUE


def env_source(name: str) -> str | None:
    """Which variable name supplied ``name`` -- for logs; never the value."""
    val = os.environ.get(NEW_PREFIX + name)
    if val is not None and val.strip() != "":
        return NEW_PREFIX + name
    return None
