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
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import uuid4

import websockets
from websockets.exceptions import ConnectionClosed, NegotiationError

from transactions import Transactions

__version__ = "1.2.0"
logger = logging.getLogger("proxy")
PROTOCOL = "ocpp1.6"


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
        async with self.connect(True) as primary:
            self.primary_connection = primary
            logger.info("Connected to primary")
            await run_until_first(
                self.from_charger(), self.from_backend(primary, True), self.secondary_loop()
            )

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
                tx = self.transactions.charger_call(frame)
                if frame[2] == "BootNotification":
                    self.boot = frame
                    self.statuses.clear()
                elif frame[2] == "StatusNotification":
                    connector = frame[3].get("connectorId")
                    if type(connector) is int and 0 <= connector <= 255:
                        self.statuses[connector] = frame
                self.mirror(frame, tx)
                await self.primary_connection.send(raw)
            else:
                pending = self.pending.pop(frame[1], None)
                if not pending:
                    logger.warning("Ignoring unmatched charger reply")
                    continue
                backend, frame[1], _ = pending
                if backend is self.primary_connection:
                    await backend.send(json.dumps(frame))
                elif backend is self.secondary_connection:
                    self.mirror(frame)

    async def from_backend(self, socket, primary):
        async for frame, raw in messages(socket, "primary" if primary else "HA"):
            if frame[0] != 2:
                self.transactions.reply(frame, primary=primary)
                if primary:
                    await self.ws.send(raw)
                elif self.boot and frame[1] == self.boot[1]:
                    self.boot = None
                continue
            if not primary and not self.transactions.translate_command(frame):
                await socket.send(json.dumps([3, frame[1], {"status": "Rejected"}]))
                continue
            # A CALL id is only unique on its own connection. Keep a separate
            # namespace on the charger, including after HA reconnects.
            now = time.monotonic()
            self.pending = {key: entry for key, entry in self.pending.items()
                            if now - entry[2] < 120}
            if len(self.pending) >= 128:
                await socket.send(json.dumps([4, frame[1], "InternalError", "Proxy busy", {}]))
                continue
            wire_id = str(uuid4())
            self.pending[wire_id] = (socket, frame[1], now)
            frame[1] = wire_id
            await self.ws.send(json.dumps(frame))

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
