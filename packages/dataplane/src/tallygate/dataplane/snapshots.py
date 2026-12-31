"""Getting snapshots from the control plane, and keeping the last good one on disk (ADR 0021)."""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
import httpx2
from redis.exceptions import RedisError

from tallygate.config.budget_state import BUDGET_STATE_PATH, BudgetStateError, read_budget_state
from tallygate.config.snapshot import CHANNEL, SnapshotError, from_file, read_signed, to_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from tallygate.config.budget_state import BudgetState
    from tallygate.config.signing import InternalSecrets
    from tallygate.config.snapshot import Snapshot
    from tallygate.dataplane.runtime import Current, Runtime

logger = logging.getLogger(__name__)

SNAPSHOT_PATH = "/internal/v1/snapshot"
SIGNATURE_HEADER = "x-tallygate-signature"


class RefusedError(Exception):
    """A snapshot that is not used. The current one stays."""


@dataclass
class SnapshotSource:
    """Polls the control plane, and swaps in each new snapshot that checks out."""

    url: str
    """Where the control plane's internal API is, such as `http://controlplane:8082`."""
    secrets: InternalSecrets = field(repr=False)
    current: Current
    build: Callable[[Snapshot], Runtime]
    path: Path | None
    """Where the last good snapshot is kept. `None` keeps none."""
    on_budgets: Callable[[BudgetState], None] | None = None
    """Gets what budgets have settled, after each poll. `None` does not ask for it."""
    poll_seconds: float = 10.0
    timeout_seconds: float = 5.0
    transport: httpx2.AsyncBaseTransport | None = None
    _snapshot: Snapshot | None = None
    _unsaved: bytes | None = field(default=None, repr=False)
    _wake: anyio.Event | None = None

    @property
    def snapshot(self) -> Snapshot | None:
        return self._snapshot

    async def load_from_disk(self) -> bool:
        """Start from the kept snapshot, if there is one that checks out."""
        if self.path is None:
            return False
        try:
            content = await anyio.Path(self.path).read_bytes()
        except FileNotFoundError:
            return False
        except OSError as error:
            logger.warning("cannot read the kept snapshot: %s", error.strerror)
            return False
        try:
            snapshot = from_file(content, self.secrets)
            await self._accept(snapshot, keep=None)
        except (SnapshotError, RefusedError) as error:
            logger.warning("the kept snapshot is not used: %s", error)
            return False
        logger.info("serving snapshot version %d from disk", snapshot.version)
        return True

    def poll_now(self) -> None:
        """Poll at once, for example when the control plane announces a new version."""
        if self._wake is not None:
            self._wake.set()

    async def poll(self) -> bool:
        """Ask the control plane once. Whether a new snapshot is in use now."""
        known = self._snapshot
        answer = await self._get(
            SNAPSHOT_PATH, {} if known is None else {"if-none-match": f'"{known.sha256}"'}
        )
        if answer is None:
            return False
        if answer.status_code == httpx2.codes.NOT_MODIFIED:
            await self._save()
            return False
        if answer.status_code != httpx2.codes.OK:
            logger.warning("the control plane answered %d for the snapshot", answer.status_code)
            return False
        data = answer.content
        try:
            snapshot = read_signed(data, answer.headers.get(SIGNATURE_HEADER, ""), self.secrets)
            await self._accept(snapshot, keep=to_file(data, answer.headers[SIGNATURE_HEADER]))
        except (SnapshotError, RefusedError) as error:
            logger.warning("a snapshot from the control plane is refused: %s", error)
            return False
        logger.info("serving snapshot version %d", snapshot.version)
        return True

    async def poll_budgets(self) -> None:
        """Ask once what budgets have settled. If that fails, what was known before stays."""
        if self.on_budgets is None:
            return
        answer = await self._get(BUDGET_STATE_PATH, {})
        if answer is None:
            return
        if answer.status_code != httpx2.codes.OK:
            logger.warning("the control plane answered %d for the budgets", answer.status_code)
            return
        signature = answer.headers.get(SIGNATURE_HEADER, "")
        try:
            state = read_budget_state(answer.content, signature, self.secrets)
        except BudgetStateError as error:
            logger.warning("the settled budgets are refused: %s", error)
            return
        self.on_budgets(state)

    async def _get(self, path: str, headers: dict[str, str]) -> httpx2.Response | None:
        headers = {"authorization": f"Bearer {self.secrets.token()}", **headers}
        try:
            async with httpx2.AsyncClient(
                transport=self.transport, timeout=self.timeout_seconds, trust_env=False
            ) as client:
                return await client.get(self.url.rstrip("/") + path, headers=headers)
        except httpx2.HTTPError as error:
            logger.warning("cannot reach the control plane: %s", type(error).__name__)
            return None

    async def run(self) -> None:
        """Poll until cancelled: every `poll_seconds`, and whenever `poll_now` is called."""
        while True:
            self._wake = anyio.Event()
            try:
                await self.poll()
                await self.poll_budgets()
            except Exception:
                # A bug in building a runtime must not stop the polls that bring the fix.
                logger.exception("polling for a snapshot failed")
            with anyio.move_on_after(self.poll_seconds):
                await self._wake.wait()

    async def _accept(self, snapshot: Snapshot, keep: bytes | None) -> None:
        current = self._snapshot
        if current is not None:
            if snapshot.version < current.version:
                raise RefusedError(
                    f"version {snapshot.version} is older than {current.version}, in use"
                )
            if snapshot.version == current.version:
                if snapshot.sha256 != current.sha256:
                    raise RefusedError(f"version {snapshot.version} came with another config")
                return
        runtime = self.build(snapshot)
        # Serve it first: a disk that cannot be written must not keep a revoked key working.
        await self.current.swap(runtime)
        self._snapshot = snapshot
        self._unsaved = keep
        await self._save()

    async def _save(self) -> None:
        """Keep the snapshot in use on disk. Tried again on each poll until it works, since a
        304 does not bring the bytes again."""
        if self._unsaved is None or self.path is None:
            return
        try:
            await anyio.to_thread.run_sync(write_safely, self.path, self._unsaved)
        except OSError as error:
            logger.warning(
                "cannot keep the snapshot on disk, so a restart needs the control plane: %s",
                error.strerror or type(error).__name__,
            )
            return
        self._unsaved = None


def write_safely(path: Path, content: bytes) -> None:
    """Replace the file in one step, readable by this user only, so that a crash leaves either
    the old snapshot or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        Path(name).chmod(0o600)
        Path(name).replace(path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


async def listen_for_changes(
    client: Redis, source: SnapshotSource, *, max_delay: float = 30.0
) -> None:
    """Poll whenever the control plane says the config changed, until cancelled.

    Each (re)subscription polls too: something may have changed while this was not listening.
    redis-py resubscribes by itself after it reconnects, and the server confirms with a
    `subscribe` message.
    """
    delay = first = min(1.0, max_delay)
    while True:
        try:
            async with client.pubsub() as pubsub:
                await pubsub.subscribe(CHANNEL)
                async for message in pubsub.listen():
                    if message["type"] in {"subscribe", "message"}:
                        delay = first
                        source.poll_now()
        except (RedisError, OSError) as error:
            logger.warning(
                "not listening for config changes, polling every %g seconds instead: %s",
                source.poll_seconds,
                type(error).__name__,
            )
        except Exception:
            # This shares a task group with the polls: a bug here must not stop them.
            logger.exception("listening for config changes failed")
        await anyio.sleep(delay)
        delay = min(delay * 2, max_delay)
