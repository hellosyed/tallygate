"""Typed Python client for the admin API.

The models are in `tallygate.sdk.models`, generated from the API's own description.
"""

from __future__ import annotations

from tallygate.sdk.client import AdminClient
from tallygate.sdk.errors import AdminApiError

__all__ = ["AdminApiError", "AdminClient"]
