"""Runs migrations on the connection that `tallygate.store.migrate` hands over.

There is no `alembic.ini`: the configuration is built in code, so that the migrations work
from an installed package and need no file next to them.
"""

from __future__ import annotations

from alembic import context

from tallygate.store.schema import metadata

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=metadata, transaction_per_migration=True)
with context.begin_transaction():
    context.run_migrations()
