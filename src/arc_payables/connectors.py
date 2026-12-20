"""Find accounting connectors by name.

A connector is a package that registers a factory in the ``arc_payables.accounting_connectors``
entry-point group::

    [project.entry-points."arc_payables.accounting_connectors"]
    xero = "arc_payables_xero:create"

The factory takes ``(settings, store)`` and returns an object that implements
``arc_payables.ports.AccountingConnector``. ``ACCOUNTING_PROVIDER`` then selects it by name. The
built-in connectors are listed here as well as in the package metadata, so they work when the code
runs from source without being installed, and a plug-in can never take a built-in name.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import EntryPoint, entry_points
from typing import Any

GROUP = "arc_payables.accounting_connectors"

BUILT_IN: dict[str, str] = {
    "mock": "arc_payables.mock_adapters:create_accounting_connector",
    "frappe": "arc_payables.frappe_adapter:create_accounting_connector",
}


class UnknownConnector(ValueError):
    """ACCOUNTING_PROVIDER names no installed connector."""


def _installed_entry_points() -> list[EntryPoint]:
    return list(entry_points(group=GROUP))


def available() -> dict[str, str]:
    """Every connector name, lower case, with the factory it loads; built-ins win over a plug-in."""
    found = {point.name.strip().lower(): point.value for point in _installed_entry_points()}
    return {**found, **BUILT_IN}


def factory(name: str) -> Callable[[Any, Any], Any]:
    name = name.strip().lower()
    known = available()
    if name not in known:
        raise UnknownConnector(
            f"ACCOUNTING_PROVIDER={name!r} names no installed connector; installed: {', '.join(sorted(known))}."
        )
    # The standard loader handles every valid form, a dotted attribute path included.
    return EntryPoint(name=name, value=known[name], group=GROUP).load()


def create(name: str, settings: Any, store: Any) -> Any:
    """Build the connector ACCOUNTING_PROVIDER names."""
    return factory(name)(settings, store)
