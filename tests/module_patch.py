"""Replace entries of ``sys.modules`` without disturbing the others."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import Any, Iterator, Mapping

_ABSENT: Any = object()

#: As a value for :func:`replaced_modules`: the module is not loaded at all.
NOT_LOADED: Any = object()


@contextmanager
def replaced_modules(modules: Mapping[str, Any]) -> Iterator[None]:
    """Swap the named modules, then put back exactly those names.

    ``mock.patch.dict(sys.modules)`` restores a snapshot of the whole table, which
    also unloads whatever was imported meanwhile. ``MainWindow`` tests start a
    thread that imports torch, and torch cannot be imported twice in one process.
    """
    saved: dict[str, Any] = {name: sys.modules.get(name, _ABSENT) for name in modules}
    try:
        for name, module in modules.items():
            if module is NOT_LOADED:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        yield
    finally:
        for name, module in saved.items():
            if module is _ABSENT:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


__all__ = ["NOT_LOADED", "replaced_modules"]
