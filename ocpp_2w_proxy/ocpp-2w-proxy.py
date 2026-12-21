"""OCPP 1.6J proxy for the Elinta HomeBox, Circle Link and Home Assistant.

Based on https://github.com/ocpp-balanz/ocpp-2w-proxy
commit 5e02d2ce3becb4c334c57e21f386906376ff537c
Copyright (c) 2025 Jens Vedel Markussen, MIT License (UPSTREAM_LICENSE).
"""

import argparse
import asyncio
import base64
import configparser
import hashlib
import json
import logging
import signal
import socket as tcp
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import uuid4

import websockets
from websockets.exceptions import ConnectionClosed, NegotiationError

from transactions import Transactions

__version__ = "1.3.0"
logger = logging.getLogger("proxy")
PROTOCOL = "ocpp1.6"
# Only CSMS→charger CALLs are serialized. Charger→CSMS traffic stays free.
COMMAND_QUEUE_SIZE = 10
COMMAND_TIMEOUT = 15
# Drop an unused HA remote-start idTag mapping if no session consumes it.
ID_TAG_MAP_TTL = 300
ID_TAG_ACTIONS = frozenset({"Authorize", "StartTransaction", "StopTransaction"})


def extract_charger_id(path: str) -> str:
    name = unquote(path.partition("?")[0].rstrip("/").split("/")[-1])
    if not name or name in (".", "..") or any(
        not c.isprintable() or c.isspace() or c in "/\\?#" for c in name
    ):
        raise ValueError("invalid charge point id")
    return name


def join_cp_url(base: str, cp_id: str) -> str:
    return base.rstrip("/") + "/" + quote(cp_id, safe="-_.~:")


class BackendConnection(websockets.connect):
    def process_redirect(self, exc):
        # Additional Authorization headers would otherwise follow redirects.
        return exc


def select_protocol(connection, offered):
    # Some OCPP 1.6 chargers omit the header. Match HA's behavior for them.
    if not offered:
        return None
    if PROTOCOL not in offered:
        raise NegotiationError("expected ocpp1.6")
    return PROTOCOL


def decode(raw) -> list:
    frame = json.loads(raw)
    if (not isinstance(frame, list) or len(frame) < 3 or type(frame[0]) is not int
            or not isinstance(frame[1], str) or not frame[1]):
        raise ValueError("invalid OCPP envelope")
    if frame[0] == 2 and len(frame) == 4 and isinstance(frame[2], str) and isinstance(frame[3], dict):
        return frame
    if frame[0] == 3 and len(frame) == 3 and isinstance(frame[2], dict):
        return frame
    if (frame[0] == 4 and len(frame) == 5 and isinstance(frame[2], str)
            and isinstance(frame[3], str) and isinstance(frame[4], dict)):
        return frame
    raise ValueError("invalid OCPP frame")


async def messages(socket, source):
    async for raw in socket:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            frame = decode(raw)
        except (ValueError, RecursionError):
            logger.warning("Ignoring malformed OCPP frame from %s", source)
            continue
        logger.debug("%s > %s", source, raw)
        yield frame, raw


async def run_until_first(*coroutines):
    """Cancel and join sibling tasks even when the session itself is cancelled."""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class IdTagMapper:
    """Translate HA's random RemoteStart idTag to a Circle Link–known tag.

    Disabled when ``configured`` is empty. Only secondary-initiated
    RemoteStartTransaction CALLs are rewritten; primary commands and physical
    RFID swipes are left untouched unless an active HA mapping matches.
    """

    def __init__(self, configured: str):
        self.configured = configured
        self.ha_tag: str | None = None
        self.expires: float | None = None

    @property
    def active(self) -> bool:
        if not self.configured or not self.ha_tag:
            return False
        if self.expires is not None and time.monotonic() >= self.expires:
            self.clear()
            return False
        return True

    def clear(self) -> None:
        self.ha_tag = None
        self.expires = None

    def on_remote_start(self, frame: list, *, primary: bool) -> None:
        if primary or not self.configured or frame[2] != "RemoteStartTransaction":
            return
        original = frame[3].get("idTag")
        if not isinstance(original, str) or not original:
            return
        self.ha_tag = original
        self.expires = time.monotonic() + ID_TAG_MAP_TTL
        frame[3] = dict(frame[3], idTag=self.configured)

    def for_ha(self, frame: list) -> list:
        """Map the configured tag back to HA's original idTag on mirrored CALLs."""
        if not self.active or frame[0] != 2 or frame[2] not in ID_TAG_ACTIONS:
            return frame
        body = frame[3]
        if not isinstance(body, dict) or body.get("idTag") != self.configured:
            return frame
        return [*frame[:3], dict(body, idTag=self.ha_tag)]

    def on_charger_call(self, frame: list) -> None:
        if frame[2] == "StopTransaction" and self.active:
            self.clear()

    def on_remote_start_result(self, status) -> None:
        if status != "Accepted":
            self.clear()


class CommandQueue:
    """Serialize CSMS→charger CALLs: one in flight, primary preferred, bounded wait."""

    def __init__(self, session, *, maxsize=COMMAND_QUEUE_SIZE, timeout=COMMAND_TIMEOUT):
        self.session = session
        self.maxsize = maxsize
        self.timeout = timeout
        self.primary: deque = deque()
        self.secondary: deque = deque()
        self.in_flight: dict | None = None
        self._timeout_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def _queued(self) -> int:
        return len(self.primary) + len(self.secondary)

    async def submit(self, socket, frame: list, *, primary: bool) -> None:
        async with self._lock:
            if self._queued() >= self.maxsize:
                await socket.send(json.dumps(
                    [4, frame[1], "InternalError", "Command queue full", {}]
                ))
                return
            now = time.monotonic()
            # Drop stale pending entries that never got a charger reply.
            self.session.pending = {
                key: entry for key, entry in self.session.pending.items()
                if now - entry[2] < 120
            }
            wire_id = str(uuid4())
            original_id = frame[1]
            action = frame[2]
            outbound = [frame[0], wire_id, action, frame[3]]
            entry = {
                "socket": socket,
                "original_id": original_id,
                "wire_id": wire_id,
                "frame": outbound,
                "action": action,
                "primary": primary,
            }
            (self.primary if primary else self.secondary).append(entry)
            await self._pump_locked()

    async def complete(self, wire_id: str, result_status=None) -> None:
        async with self._lock:
            if not self.in_flight or self.in_flight["wire_id"] != wire_id:
                return
            entry = self.in_flight
            self._cancel_timeout()
            self.in_flight = None
            if entry["action"] == "RemoteStartTransaction" and not entry["primary"]:
                self.session.id_tags.on_remote_start_result(result_status)
            await self._pump_locked()

    async def discard(self, *, secondary_only: bool = False) -> None:
        """Drop queued/in-flight commands when a link drops."""
        async with self._lock:
            if secondary_only:
                self.secondary.clear()
                if self.in_flight and not self.in_flight["primary"]:
                    self._cancel_timeout()
                    self.session.pending.pop(self.in_flight["wire_id"], None)
                    self.in_flight = None
                    await self._pump_locked()
                return
            self.primary.clear()
            self.secondary.clear()
            self._cancel_timeout()
            if self.in_flight:
                self.session.pending.pop(self.in_flight["wire_id"], None)
            self.in_flight = None

    def _cancel_timeout(self) -> None:
        if self._timeout_task is not None:
            self._timeout_task.cancel()
            self._timeout_task = None

    async def _pump_locked(self) -> None:
        if self.in_flight:
            return
        if self.primary:
            entry = self.primary.popleft()
        elif self.secondary:
            entry = self.secondary.popleft()
        else:
            return
        now = time.monotonic()
        if len(self.session.pending) >= 128:
            try:
                await entry["socket"].send(json.dumps(
                    [4, entry["original_id"], "InternalError", "Proxy busy", {}]
                ))
            except Exception:
                logger.debug("Could not reject command; backend already gone")
            await self._pump_locked()
            return
        self.in_flight = entry
        self.session.pending[entry["wire_id"]] = (
            entry["socket"], entry["original_id"], now, entry["action"],
        )
        try:
            await self.session.ws.send(json.dumps(entry["frame"]))
        except Exception:
            logger.warning("Failed to send CSMS command to charger")
            self.session.pending.pop(entry["wire_id"], None)
            self.in_flight = None
            await self._pump_locked()
            return
        self._timeout_task = asyncio.create_task(self._on_timeout(entry["wire_id"]))

    async def _on_timeout(self, wire_id: str) -> None:
        try:
            await asyncio.sleep(self.timeout)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if not self.in_flight or self.in_flight["wire_id"] != wire_id:
                return
            entry = self.in_flight
            self.session.pending.pop(wire_id, None)
            self.in_flight = None
            self._timeout_task = None
            try:
                await entry["socket"].send(json.dumps(
                    [4, entry["original_id"], "InternalError", "Command timeout", {}]
                ))
            except Exception:
                logger.debug("Could not report command timeout; backend already gone")
            if entry["action"] == "RemoteStartTransaction" and not entry["primary"]:
                self.session.id_tags.clear()
            await self._pump_locked()


class Session:
    def __init__(self, ws, settings, transactions):
        self.ws = ws
        self.settings = settings
        self.transactions = transactions
        self.primary_connection = self.secondary_connection = None
        self.pending = {}
        # The first few frames often arrive before the HA handshake finishes.
        self.outbox = asyncio.Queue(maxsize=64)
        self.boot = None
        self.statuses = {}
        self.id_tags = IdTagMapper(settings.get("ha_remote_start_id_tag", "").strip())
        self.commands = CommandQueue(
            self,
            maxsize=settings.getint("command_queue_size", COMMAND_QUEUE_SIZE),
            timeout=settings.getfloat("command_timeout", COMMAND_TIMEOUT),
        )

    def connect(self, primary):
        cfg = self.settings
        role = "primary" if primary else "secondary"
        key = "server" if primary else "secondary_server"
        cp_id = cfg["server_cp_id" if primary else "secondary_cp_id"]
        url = join_cp_url(cfg[key], cp_id)
        password = cfg.get("server_auth_password" if primary else "secondary_auth_password")
        headers = {}
        if password:
            token = base64.b64encode(f"{cp_id}:{password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        elif not primary and "Authorization" in self.ws.request.headers:
            headers["Authorization"] = self.ws.request.headers["Authorization"]
        logger.info("Connecting to %s %s", role, url)
        # websockets uses the system trust store and hostname verification for wss.
        return BackendConnection(
            url, subprotocols=[PROTOCOL], additional_headers=headers,
            user_agent_header=self.ws.request.headers.get("User-Agent", "ocpp-2w-proxy"),
            ping_interval=cfg.getfloat("upstream_ping_interval", 20),
            ping_timeout=cfg.getfloat("upstream_ping_timeout", 20),
            open_timeout=cfg.getfloat(role + "_open_timeout", 15 if primary else 5),
            close_timeout=2, compression=None, proxy=None,
        )

    async def bridge(self):
        # The primary is authoritative. Never substitute HA on a primary outage.
        try:
            async with self.connect(True) as primary:
                self.primary_connection = primary
                logger.info("Connected to primary")
                await run_until_first(
                    self.from_charger(), self.from_backend(primary, True), self.secondary_loop()
                )
        finally:
            await self.commands.discard()
            self.id_tags.clear()

    def mirror(self, frame, tx=None):
        if self.outbox is None:
            return
        try:
            self.outbox.put_nowait((frame, tx))
        except asyncio.QueueFull:
            logger.warning("HA is behind, reconnecting secondary")
            self.outbox = None
            if self.secondary_connection:
                self.secondary_connection.transport.abort()

    async def from_charger(self):
        async for frame, raw in messages(self.ws, "charger"):
            if frame[0] == 2:
                # Charger→CSMS CALLs stay unserialized so Authorize/Start can
                # proceed while a CSMS command is still in flight.
                tx = self.transactions.charger_call(frame)
                mirrored = self.id_tags.for_ha(frame)
                self.id_tags.on_charger_call(frame)
                if frame[2] == "BootNotification":
                    self.boot = frame
                    self.statuses.clear()
                elif frame[2] == "StatusNotification":
                    connector = frame[3].get("connectorId")
                    if type(connector) is int and 0 <= connector <= 255:
                        self.statuses[connector] = frame
                self.mirror(mirrored, tx)
                await self.primary_connection.send(raw)
            else:
                pending = self.pending.pop(frame[1], None)
                if not pending:
                    logger.warning("Ignoring unmatched charger reply")
                    continue
                backend, original_id, _, action = pending
                wire_id = frame[1]
                frame[1] = original_id
                status = frame[2].get("status") if frame[0] == 3 and isinstance(frame[2], dict) else None
                if backend is self.primary_connection:
                    await backend.send(json.dumps(frame))
                elif backend is self.secondary_connection:
                    self.mirror(frame)
                await self.commands.complete(
                    wire_id, status if action == "RemoteStartTransaction" else None
                )

    async def from_backend(self, socket, primary):
        async for frame, raw in messages(socket, "primary" if primary else "HA"):
            if frame[0] != 2:
                # CALLRESULT/CALLERROR for charger-originated calls: never queued.
                self.transactions.reply(frame, primary=primary)
                if primary:
                    await self.ws.send(raw)
                elif self.boot and frame[1] == self.boot[1]:
                    self.boot = None
                continue
            if not primary and not self.transactions.translate_command(frame):
                await socket.send(json.dumps([3, frame[1], {"status": "Rejected"}]))
                continue
            # Rewrite HA RemoteStart idTag before the frame is queued/sent.
            self.id_tags.on_remote_start(frame, primary=primary)
            # A CALL id is only unique on its own connection. Keep a separate
            # namespace on the charger, including after HA reconnects.
            await self.commands.submit(socket, frame, primary=primary)

    async def send_to_ha(self, socket, queue):
        while True:
            frame, tx = await queue.get()
            if tx is not None:
                frame = await tx.for_ha(frame)
            async with asyncio.timeout(10):
                await socket.send(json.dumps(frame))

    async def secondary_loop(self):
        retry = self.settings.getfloat("secondary_retry_interval", 5)
        while True:
            try:
                async with self.connect(False) as socket:
                    self.secondary_connection = socket
                    logger.info("Connected to secondary")
                    if self.outbox is None:
                        # Resynchronise current state, never replay commands or
                        # create duplicate transactions after a link failure.
                        self.outbox = asyncio.Queue(maxsize=64)
                        if self.boot:
                            await socket.send(json.dumps(self.boot))
                        for status in list(self.statuses.values()):
                            await socket.send(json.dumps(status))
                    await run_until_first(
                        self.from_backend(socket, False), self.send_to_ha(socket, self.outbox)
                    )
                logger.warning("Secondary disconnected")
            except Exception as exc:
                logger.warning("Secondary unavailable (%s)", exc)
            finally:
                await self.commands.discard(secondary_only=True)
                self.pending = {key: entry for key, entry in self.pending.items()
                                if entry[0] is not self.secondary_connection}
                self.secondary_connection = None
                self.outbox = None
                self.transactions.disconnected(secondary_only=True)
            logger.info("Retrying secondary in %ss. Primary stays connected", retry)
            await asyncio.sleep(retry)


class Proxy:
    """Own exactly one charger and its two upstream sockets."""

    def __init__(self, settings, state_path):
        self.state_path = state_path
        self.settings = settings
        self.lock = asyncio.Lock()
        self.session = self.task = self.charger_id = None

    async def __call__(self, websocket):
        try:
            charger_id = extract_charger_id(websocket.request.path)
        except ValueError:
            await websocket.close(1008, "invalid charge point id")
            return

        # A silent Wi-Fi loss must eventually take the upstream connections
        # down. TCP probes don't require a WebSocket PONG from the Elinta.
        sock = websocket.transport.get_extra_info("socket")
        if sock and hasattr(tcp, "TCP_KEEPIDLE"):
            sock.setsockopt(tcp.SOL_SOCKET, tcp.SO_KEEPALIVE, 1)
            sock.setsockopt(tcp.IPPROTO_TCP, tcp.TCP_KEEPIDLE, 60)
            sock.setsockopt(tcp.IPPROTO_TCP, tcp.TCP_KEEPINTVL, 15)
            sock.setsockopt(tcp.IPPROTO_TCP, tcp.TCP_KEEPCNT, 4)

        async with self.lock:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            if charger_id != self.charger_id:
                identity = [charger_id, self.settings["server"], self.settings["server_cp_id"],
                            self.settings["secondary_server"], self.settings["secondary_cp_id"]]
                scope = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                self.transactions = Transactions(self.state_path, scope)
                self.charger_id = charger_id
            self.transactions.disconnected()
            logger.info("Charger %s connected (%s)", charger_id, websocket.subprotocol or "implicit ocpp1.6")
            self.session = Session(websocket, self.settings, self.transactions)
            task = self.task = asyncio.create_task(
                run_until_first(websocket.wait_closed(), self.session.bridge())
            )

        try:
            await task
        except ConnectionClosed:
            logger.warning("Upstream connection closed")
        except Exception as exc:
            logger.error("Session failed: %s", exc)
        finally:
            if self.task is task:
                self.session = self.task = None
            await websocket.close()


async def serve(config, state_path=None):
    for name, level in config["logging"].items():
        logging.getLogger(name).setLevel(level)
    host = config["host"]
    handler = Proxy(config["ext-server"], state_path)
    # The Elinta HomeBox Slim doesn't answer WebSocket PINGs.
    server = await websockets.serve(
        handler, host["addr"], host.getint("port"), subprotocols=[PROTOCOL],
        select_subprotocol=select_protocol, ping_interval=None, ping_timeout=None,
        compression=None, close_timeout=2,
    )
    logger.info("Proxy ready on %s:%s. Charger-facing WebSocket pings disabled",
                host["addr"], host["port"])
    return server, handler


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", default="ocpp-2w-proxy.ini")
    parser.add_argument("--state", type=Path, help="File for active transaction ID pairs")
    args = parser.parse_args()
    config = configparser.ConfigParser(interpolation=None)
    with open(args.config, encoding="utf-8") as file:
        config.read_file(file)
    server, _ = await serve(config, args.state)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, server.close)
    await server.wait_closed()


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
