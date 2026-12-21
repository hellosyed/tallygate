"""Finds the adapters that are installed.

A package adds one with an entry point, whose name is the provider's `type` in the configuration:

    [project.entry-points."tallygate.providers"]
    my_provider = "my_package.adapter:MyAdapter"
"""

from __future__ import annotations

from importlib.metadata import entry_points

from tallygate.providers.adapter import ProviderAdapter

GROUP = "tallygate.providers"


class UnknownProviderError(LookupError):
    """No installed package has an adapter for this type."""


def adapter_type(name: str) -> type[ProviderAdapter]:
    """The adapter for a provider type. Its code is loaded only now, when somebody uses it."""
    installed = entry_points(group=GROUP)
    if name not in installed.names:
        known = ", ".join(sorted(installed.names))
        raise UnknownProviderError(f"there is no provider type {name}; installed are {known}")
    found = installed[name].load()
    if not (isinstance(found, type) and issubclass(found, ProviderAdapter)):
        raise TypeError(f"the entry point {name} in {GROUP} is not a ProviderAdapter")
    return found
