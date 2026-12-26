"""Mineflayer backend: a real game client behind ``WorldAdapter`` (RFC-0001 Phase D).

``MineflayerWorldAdapter`` runs the Node.js sidecar in ``mineflayer-sidecar/``
and talks newline-delimited JSON with it over stdin/stdout, so there is no port
to secure. The sidecar joins the server as an ordinary player: it walks, digs
and places under the game's own rules and has no command access.

Authorization, reach limits, idempotency and audit stay in ``ActionService``
and ``ControllerService``. A sidecar that crashes or hangs can only fail
requests:

- One process is one server connection. When either ends, reads return nothing,
  new operations are refused, and a new process is started with backoff.
- An operation whose process died, or that ignored its deadline and the stop
  after it (the process is then killed), raises ``BackendOutcomeUnknownError``,
  so the same request ID is never dispatched again.
- The sidecar runs one operation at a time, and stops acting when the bridge
  goes silent or its stdin closes.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..minecraft.actions import ActionType, BackendOutcomeUnknownError, handler_table
from ..minecraft.mc_api import LastAttacker
from .contracts import BackendKind, Capabilities, CraftingMode, MovementMode, SupportLevel

__all__ = ["MineflayerWorldAdapter", "SidecarError", "default_sidecar_command"]

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
_USERNAME = re.compile(r"^[A-Za-z0-9_]{3,16}$")
# One line holds a whole reply; an inventory is a few kilobytes.
_MAX_LINE = 4 * 1024 * 1024
# npm packages run in the sidecar, so it never sees the bridge's tokens.
_PASSED_ENVIRONMENT = ("PATH", "HOME", "LANG", "TMPDIR", "SYSTEMROOT")
_PHYSICAL_ACTIONS = frozenset(
    {
        ActionType.WALK_TO,
        ActionType.BREAK_BLOCK,
        ActionType.PLACE_BLOCK,
        ActionType.ATTACK,
        ActionType.EAT,
        ActionType.HEAL,
    }
)


class SidecarError(Exception):
    """The sidecar answered with an error: the request ended and took no effect."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ConnectionLostError(ConnectionError):
    """The process ended before it answered."""


def default_sidecar_command(directory: str | Path, node: str = "node") -> list[str]:
    """Return the command for the sidecar in ``directory``, checking it is installed."""
    root = Path(directory).resolve()
    if not (root / "index.js").is_file():
        raise ValueError(f"no Mineflayer sidecar in {root}")
    if not (root / "node_modules" / "mineflayer").is_dir():
        raise ValueError(f"the Mineflayer sidecar is not installed; run: npm ci --prefix {root}")
    return [node, str(root / "index.js")]


class _Session:
    """One sidecar process and its single server connection."""

    def __init__(self, process: asyncio.subprocess.Process, on_death: Callable[[str], None]):
        self._process = process
        self._on_death = on_death
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._hello: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self.closed = asyncio.Event()
        self.end_reason = "the sidecar process ended"
        self._tasks = [
            asyncio.create_task(self._read(), name="mineflayer-read"),
            asyncio.create_task(self._log(), name="mineflayer-log"),
        ]

    @classmethod
    async def start(cls, command: Sequence[str], on_death: Callable[[str], None]) -> _Session:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={key: os.environ[key] for key in _PASSED_ENVIRONMENT if key in os.environ},
            limit=_MAX_LINE,
            # Ctrl-C goes to the bridge, which then closes the sidecar.
            start_new_session=True,
        )
        return cls(process, on_death)

    async def handshake(self, timeout: float) -> None:
        async with asyncio.timeout(timeout):
            version = await self._hello
        if version != PROTOCOL_VERSION:
            raise ConnectionError(
                f"the sidecar speaks protocol {version}, expected {PROTOCOL_VERSION}"
            )

    def send(
        self, method: str, params: Mapping[str, Any]
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        """Write one request; the future resolves with its reply."""
        request_id = next(self._ids)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        # An abandoned request's error is not worth an "exception never retrieved".
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        if self.closed.is_set():
            future.set_exception(_ConnectionLostError(self.end_reason))
            return request_id, future
        self._pending[request_id] = future
        line = json.dumps({"id": request_id, "method": method, "params": dict(params)})
        assert self._process.stdin is not None
        self._process.stdin.write(line.encode() + b"\n")
        return request_id, future

    async def request(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float = 5.0
    ) -> dict[str, Any]:
        request_id, future = self.send(method, params or {})
        try:
            async with asyncio.timeout(timeout):
                return await future
        finally:
            self._pending.pop(request_id, None)

    def kill(self) -> None:
        # Refuse new requests now, not when the pipe is seen to close.
        self.closed.set()
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()

    async def aclose(self, timeout: float = 3.0) -> None:
        """Let the bot leave the server, then make sure the process is gone."""
        if self._process.stdin is not None:
            self._process.stdin.close()
        try:
            async with asyncio.timeout(timeout):
                await self._process.wait()
        except TimeoutError:
            self.kill()
            await self._process.wait()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            while line := await self._process.stdout.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    logger.warning("Ignored malformed sidecar output")
                    continue
                if isinstance(message, dict):
                    self._receive(message)
        except ValueError:
            # A line above the limit: the stream can no longer be trusted.
            logger.error("Sidecar output line too long; restarting it")
            self.kill()
        finally:
            self.closed.set()
            lost = _ConnectionLostError(self.end_reason)
            if not self._hello.done():
                self._hello.set_exception(lost)
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(lost)
            self._pending.clear()

    def _receive(self, message: dict[str, Any]) -> None:
        event = message.get("event")
        if event == "hello":
            if not self._hello.done():
                self._hello.set_result(message.get("protocol", 0))
        elif event == "died":
            self._on_death(str(message.get("message", "")))
        elif event == "end":
            self.end_reason = f"the server connection ended: {message.get('reason')}"
        elif (future := self._pending.pop(message.get("id", 0), None)) and not future.done():
            error = message.get("error")
            if error is None:
                future.set_result(message.get("result") or {})
            else:
                future.set_exception(
                    SidecarError(str(error.get("code")), str(error.get("message")))
                )

    async def _log(self) -> None:
        assert self._process.stderr is not None
        with contextlib.suppress(ValueError):
            while line := await self._process.stderr.readline():
                logger.info("sidecar: %s", line.decode(errors="replace").rstrip()[:500])


class MineflayerWorldAdapter:
    """``WorldAdapter`` over a Mineflayer game client, plus its physical operations."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        host: str,
        port: int,
        username: str,
        version: str,
        connect_timeout: float = 60.0,
        ping_interval: float = 1.0,
        ping_timeout: float = 3.0,
        deadline_margin: float = 2.0,
        stop_grace: float = 6.0,
        max_backoff: float = 30.0,
    ) -> None:
        if not _USERNAME.fullmatch(username):
            raise ValueError(f"{username!r} is not a valid Minecraft username")
        self._command = list(command)
        self._login = {"host": host, "port": port, "username": username, "version": version}
        self._version = version
        self._connect_timeout = connect_timeout
        self._ping_interval = ping_interval
        self._ping_timeout = ping_timeout
        self._deadline_margin = deadline_margin
        self._stop_grace = stop_grace
        self._max_backoff = max_backoff
        self._session: _Session | None = None
        self._keeper: asyncio.Task[None] | None = None
        self._deaths: deque[str] = deque(maxlen=64)

    # ── Lifecycle ────────────────────────────────────────────────────

    async def connect(self, retries: int = 4) -> None:
        """Join the server, and rejoin whenever the connection ends until closed.

        A failed first join is retried: Paper refuses a client that reconnects
        within four seconds, as a quickly restarted bridge does.
        """
        if self._keeper is not None:
            return
        for attempt in itertools.count(1):
            try:
                self._session = await self._join()
                break
            except ConnectionError as exc:
                if attempt >= retries:
                    raise
                logger.warning("Mineflayer could not join (attempt %d): %s", attempt, exc)
                await asyncio.sleep(attempt)
        self._keeper = asyncio.create_task(self._keep_connected(), name="mineflayer-keeper")

    async def disconnect(self) -> None:
        """Leave the server. A no-op when never connected."""
        if self._keeper is not None:
            self._keeper.cancel()
            await asyncio.gather(self._keeper, return_exceptions=True)
            self._keeper = None
        session, self._session = self._session, None
        if session is not None:
            await session.aclose()

    async def _join(self) -> _Session:
        session = await _Session.start(self._command, self._deaths.append)
        try:
            await session.handshake(self._connect_timeout)
            joined = await session.request("connect", self._login, timeout=self._connect_timeout)
        except BaseException as exc:
            session.kill()
            await session.aclose()
            if isinstance(exc, SidecarError | TimeoutError):
                raise ConnectionError(f"Mineflayer could not join: {exc or 'timed out'}") from exc
            raise
        logger.info("Mineflayer joined as %s (%s)", joined.get("username"), joined.get("version"))
        return session

    async def _keep_connected(self) -> None:
        loop = asyncio.get_running_loop()
        backoff = 1.0
        while True:
            session = self._session
            if session is not None:
                joined = loop.time()
                await self._watch(session)
                self._session = None
                await session.aclose()
                logger.warning("Mineflayer disconnected: %s", session.end_reason)
                # Only a connection that held counts as recovered, so two
                # clients kicking each other do not do it every second.
                if loop.time() - joined > 60:
                    backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff)
            try:
                self._session = await self._join()
            except (OSError, ValueError) as exc:
                logger.warning("Mineflayer could not rejoin: %s", exc)

    async def _watch(self, session: _Session) -> None:
        """Ping until the process ends; kill one that stops answering."""
        while not session.closed.is_set():
            try:
                await session.request("ping", timeout=self._ping_timeout)
            except (TimeoutError, SidecarError):
                session.end_reason = "the sidecar stopped answering"
                session.kill()
                await session.closed.wait()
            except ConnectionError:
                return
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._ping_interval):
                    await session.closed.wait()

    # ── Operations used by the action handlers ───────────────────────

    async def operate(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        deadline: float,
        interrupted: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any]:
        """Run one physical operation to its end and return its result.

        ``interrupted`` is polled; once true, the operation is asked to stop
        and its final answer is still awaited, so a stop that arrives too late
        reports the completed action. Raises ``SidecarError`` when the
        operation ended without its effect, ``ConnectionError`` when it was
        never sent, and ``BackendOutcomeUnknownError`` when it was sent and no
        answer can be had.
        """
        session = self._session
        if session is None or session.closed.is_set():
            raise ConnectionError("the Mineflayer client is not connected")
        loop = asyncio.get_running_loop()
        operation, reply = session.send(method, {**params, "deadline_ms": int(deadline * 1000)})
        # The sidecar enforces the deadline; this is for one that does not.
        overdue = loop.time() + deadline + self._deadline_margin
        stopped_at: float | None = None
        try:
            while True:
                await asyncio.wait({reply}, timeout=0.05)
                if reply.done():
                    return reply.result()
                now = loop.time()
                if stopped_at is None:
                    if interrupted() or now >= overdue:
                        session.send("stop", {"operation": operation})
                        stopped_at = now
                elif now - stopped_at >= self._stop_grace:
                    # Never start another operation beside one that may still
                    # be acting: end the client, and with it the connection.
                    session.end_reason = f"{method} did not stop"
                    session.kill()
                    raise BackendOutcomeUnknownError(f"{method} did not stop when asked")
        except _ConnectionLostError as exc:
            raise BackendOutcomeUnknownError(f"{exc} during {method}") from exc
        except asyncio.CancelledError:
            if stopped_at is None:
                session.send("stop", {"operation": operation})
            raise

    async def snapshot(self) -> dict[str, Any] | None:
        """Return the client's current state, or None while disconnected."""
        return await self._read("observe")

    async def nearby_entities(self, radius: float) -> list[dict[str, Any]] | None:
        """Return entities within ``radius``, nearest first, or None while disconnected."""
        reply = await self._read("entities", {"radius": radius})
        return None if reply is None else reply["entities"]

    async def find_blocks(self, block: str, radius: int, count: int) -> dict[str, Any] | None:
        """Return the nearest visible-sided blocks of a type or family, None while disconnected."""
        return await self._read("find_blocks", {"block": block, "radius": radius, "count": count})

    async def _read(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | None:
        session = self._session
        if session is None:
            return None
        try:
            return await session.request(method, params)
        except (ConnectionError, TimeoutError, SidecarError):
            return None

    # ── WorldAdapter ─────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self._session is not None and not self._session.closed.is_set()

    @property
    def capabilities(self) -> Capabilities:
        handlers = handler_table(BackendKind.MINEFLAYER.value)
        return Capabilities(
            backend=BackendKind.MINEFLAYER,
            movement=MovementMode.PHYSICAL,
            crafting=CraftingMode.VANILLA,
            world_edit=False,
            max_interaction_distance=4.5,
            supported_versions=[self._version],
            actions={
                **{
                    action: SupportLevel.PHYSICAL
                    if action in _PHYSICAL_ACTIONS
                    else SupportLevel.SUPPORTED
                    for action in handlers
                },
                ActionType.STOP: SupportLevel.SUPPORTED,
            },
        )

    async def get_player_pos(self) -> tuple[float, float, float] | None:
        state = await self.snapshot()
        if state is None:
            return None
        x, y, z = state["position"]
        return float(x), float(y), float(z)

    async def get_player_info(self) -> dict[str, Any]:
        state = await self.snapshot()
        if state is None:
            return {"online": False}
        x, y, z = state["position"]
        return {
            "online": True,
            "name": self._login["username"],
            "pos": {"x": x, "y": y, "z": z},
            "world": state["dimension"],
            "health": state["health"],
            "food": state["food"],
            "gamemode": state["game_mode"],
            "selected_item_slot": state["held_slot"],
        }

    async def get_hurt_by_entity(self) -> bool:
        return await self.get_last_attacker() is not None

    async def get_last_attacker(self, max_age_ticks: int = 60) -> LastAttacker | None:
        state = await self.snapshot()
        attacker = state and state.get("attacker")
        if not attacker or attacker["age_ticks"] > max_age_ticks:
            return None
        kind = attacker["type"]
        return LastAttacker(
            entity_type=f"minecraft:{kind}" if kind else None,
            uuid=attacker["uuid"],
            ticks_since=attacker["age_ticks"],
        )

    async def get_death_messages(self) -> list[str]:
        messages = list(self._deaths)
        self._deaths.clear()
        return messages

    async def get_chat_events(self) -> list[Any]:
        # Chat commands belong to the built-in agent, which does not run on
        # this backend; a client also cannot verify who sent a message.
        return []

    async def get_block(self, x: int, y: int, z: int) -> str:
        """Return the block name, or ``"unknown"`` where no chunk is loaded."""
        reply = await self._read("block_at", {"x": int(x), "y": int(y), "z": int(z)})
        return (reply and reply["block"]) or "unknown"

    async def get_biome(self, x: int, y: int, z: int) -> str:
        reply = await self._read("block_at", {"x": int(x), "y": int(y), "z": int(z)})
        return (reply and reply["biome"]) or "unknown"

    async def post_to_chat(self, message: str) -> None:
        """Say ``message``; the sidecar refuses anything the client would run as a command."""
        session = self._session
        if session is None:
            raise ConnectionError("the Mineflayer client is not connected")
        try:
            await session.request("chat", {"message": message})
        except (_ConnectionLostError, TimeoutError) as exc:
            raise BackendOutcomeUnknownError("no answer to chat") from exc

    async def get_time(self) -> str:
        state = await self.snapshot()
        return "" if state is None or state["time"] is None else str(state["time"])

    async def get_players_online(self) -> list[str]:
        state = await self.snapshot()
        return [] if state is None else list(state["players"])
