"""Network regressions for a single Elinta charger with two independent CSMSs."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import websockets

from test_proxy import (
    SECONDARY_ID, Capture, Csms, basic_header, charger_connect, free_port,
    load_runtime, start_proxy, stop_proxy, write_runtime_ini,
)

BOOT = [2, "boot", "BootNotification", {"chargePointVendor": "Elinta", "chargePointModel": "HomeBox Slim"}]
STATUS = [2, "status", "StatusNotification", {"connectorId": 1, "status": "Available", "errorCode": "NoError"}]


async def receive(socket):
    return json.loads(await asyncio.wait_for(socket.recv(), 2))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.module, self.render = load_runtime()
        self.primary, self.ha = Csms(), Csms()
        self.primary_port = await self.primary.start()
        self.addAsyncCleanup(self.primary.stop)
        self.addAsyncCleanup(self.ha.stop)
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.port = free_port()

    async def start(self, ha_port, ha_password=None):
        config = write_runtime_ini(
            self.render, self.directory, self.port, f"ws://127.0.0.1:{self.primary_port}/",
            f"ws://127.0.0.1:{ha_port}/", None, secondary_password=ha_password,
        )
        self.logs = Capture()
        task = await start_proxy(self.module, config, self.logs)
        self.addAsyncCleanup(stop_proxy, self.module, task)

    async def connect(self, **kwargs):
        charger = await charger_connect(self.port, SECONDARY_ID, **kwargs)
        self.addAsyncCleanup(charger.close)
        return charger

    async def test_same_id_and_reversed_results(self):
        await self.start(await self.ha.start())
        charger = await self.connect()
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda: backend.connections, "backend connect")
        await self.primary.connections[0].send(json.dumps([2, "1", "Reset", {"type": "Soft"}]))
        first = await receive(charger)
        # HA's CALL stays queued until the in-flight primary command completes.
        await self.ha.connections[0].send(json.dumps([2, "1", "GetConfiguration", {}]))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(charger.recv(), timeout=0.2)
        await charger.send(json.dumps([3, first[1], {"status": "Accepted"}]))
        await self.primary.wait_until(lambda: self.primary.inbox, "primary result")
        second = await receive(charger)
        self.assertNotEqual(first[1], second[1])
        self.assertLessEqual(len(second[1]), 36)
        self.assertEqual(second[2], "GetConfiguration")
        await charger.send(json.dumps([4, second[1], "NotSupported", "error", {}]))
        await self.ha.wait_until(lambda: self.ha.inbox, "HA result")
        self.assertEqual(list(map(json.loads, self.primary.inbox)), [[3, "1", {"status": "Accepted"}]])
        self.assertEqual(list(map(json.loads, self.ha.inbox)), [[4, "1", "NotSupported", "error", {}]])

    async def test_unavailable_ha_recovers_boot_and_latest_status(self):
        ha_port = free_port()
        await self.start(ha_port)
        charger = await self.connect()
        await charger.send(json.dumps(BOOT))
        await self.primary.wait_until(lambda: self.primary.inbox, "primary boot")
        reply = [3, "boot", {"status": "Accepted", "interval": 60, "currentTime": "2025-01-03T08:00:00Z"}]
        await self.primary.connections[0].send(json.dumps(reply))
        self.assertEqual(await receive(charger), reply)
        await charger.send(json.dumps(STATUS))
        latest = [2, "status2", "StatusNotification", dict(STATUS[3], status="Preparing")]
        await charger.send(json.dumps(latest))
        await self.primary.wait_until(lambda: len(self.primary.inbox) == 3, "primary status")
        self.ha.server = await websockets.serve(
            self.ha.handler, "127.0.0.1", ha_port, subprotocols=["ocpp1.6"]
        )
        await self.ha.wait_until(lambda: len(self.ha.inbox) >= 2, "HA startup replay")
        self.assertEqual(list(map(json.loads, self.ha.inbox)), [BOOT, latest])
        await self.ha.connections[0].send(json.dumps(reply))
        await self.ha.connections[0].close()
        await self.ha.wait_until(lambda: len(self.ha.inbox) >= 3, "HA reconnect")
        # A confirmed boot would be interpreted by HA as a spurious reboot.
        self.assertEqual(list(map(json.loads, self.ha.inbox)), [BOOT, latest, latest])
        self.assertEqual(len(self.primary.connections), 1)

    async def test_slow_ha_handshake_does_not_block_primary(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def hold(connection, request):
            waiting.set()
            await release.wait()

        self.ha.server = await websockets.serve(
            self.ha.handler, "127.0.0.1", 0, process_request=hold, subprotocols=["ocpp1.6"]
        )
        await self.start(self.ha.server.sockets[0].getsockname()[1])
        charger = await self.connect()
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            await charger.send(json.dumps(BOOT))
            await self.primary.wait_until(lambda: self.primary.inbox, "primary blocked", timeout=0.6)
            self.assertEqual(json.loads(self.primary.inbox[0]), BOOT)
        finally:
            release.set()
        await self.ha.wait_until(lambda: self.ha.inbox, "boot lost during handshake")
        self.assertEqual(json.loads(self.ha.inbox[0]), BOOT)

    async def test_reconnect_discards_old_commands_and_malformed_frames(self):
        await self.start(await self.ha.start())
        charger = await self.connect()
        await self.ha.wait_until(lambda: self.ha.connections, "HA connect")
        command = json.dumps([2, "1", "GetConfiguration", {}])
        await self.ha.connections[0].send(command)
        old = await receive(charger)
        await self.ha.connections[0].close()
        await self.ha.wait_until(lambda: len(self.ha.connections) == 2, "HA reconnect")
        await self.ha.connections[1].send(command)
        # HA has reconnected, but the charger is still answering the old call.
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(charger.recv(), timeout=0.1)
        await charger.send(json.dumps([3, old[1], {"stale": True}]))
        new = await receive(charger)
        self.assertNotEqual(new[1], old[1])
        for raw in ("oops", "[2]", '[2, "x", "Heartbeat"]', '[3, "x", null]', b"\xff"):
            await charger.send(raw)
        await charger.send(json.dumps([3, new[1], {}]))
        await self.ha.wait_until(lambda: self.ha.inbox, "HA missing new response")
        self.assertEqual(list(map(json.loads, self.ha.inbox)), [[3, "1", {}]])
        self.assertFalse(self.primary.inbox)

    async def test_ha_authorization_key_and_implicit_16(self):
        password = "HA%key"
        await self.start(await self.ha.start(), password)
        async with websockets.connect(
            f"ws://127.0.0.1:{self.port}/{SECONDARY_ID}", proxy=None,
            additional_headers={"Authorization": "Basic charger"},
        ) as charger:
            self.assertIsNone(charger.subprotocol)
            await charger.send(json.dumps(BOOT))
            for backend in (self.primary, self.ha):
                await backend.wait_until(lambda: backend.inbox, "missing boot")
                self.assertEqual(backend.connections[0].subprotocol, "ocpp1.6")
            self.assertNotIn("Authorization", self.primary.connections[0].request.headers)
            token = basic_header(SECONDARY_ID, password)
            self.assertEqual(self.ha.connections[0].request.headers["Authorization"], token)
            for sensitive in (password, token, "HomeBox Slim"):
                self.assertNotIn(sensitive, "\n".join(self.logs.messages))

    async def test_replacing_charger_closes_both_old_upstreams(self):
        await self.start(await self.ha.start())
        first = await self.connect()
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda: backend.connections, "first session missing")
        second = await self.connect()
        await second.send(json.dumps(BOOT))
        await asyncio.wait_for(first.wait_closed(), 3)
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda: backend.inbox, "second session missing")
            self.assertIsNotNone(backend.connections[0].close_code)
            self.assertEqual(len(backend.connections), 2)
            self.assertEqual(json.loads(backend.inbox[0]), BOOT)

    async def test_unexpected_protocol_cannot_replace_charger(self):
        await self.start(await self.ha.start())
        charger = await self.connect()
        # The server logs the expected handshake error after the client disconnects.
        self.enterContext(self.assertLogs("websockets.server", level="ERROR"))
        with self.assertRaises(websockets.exceptions.InvalidStatus):
            async with websockets.connect(
                f"ws://127.0.0.1:{self.port}/bad", subprotocols=["ocpp2.0.1"], proxy=None
            ):
                self.fail("proxy accepted an incompatible version")
        await charger.send(json.dumps(BOOT))
        await self.primary.wait_until(lambda: self.primary.inbox, "original session was lost")

    async def test_credentials_cannot_follow_redirect(self):
        # Even with Basic auth enabled a 302 from HA must not redirect
        # the password to the other CSMS.
        async def redirect(connection, request):
            response = connection.respond(302, "Redirect")
            response.headers["Location"] = f"ws://127.0.0.1:{self.primary_port}/wrong"
            return response

        self.ha.server = await websockets.serve(
            self.ha.handler, "127.0.0.1", 0, process_request=redirect, subprotocols=["ocpp1.6"]
        )
        await self.start(self.ha.server.sockets[0].getsockname()[1], "HA%key")
        charger = await self.connect()
        await charger.send(json.dumps(BOOT))
        await self.primary.wait_until(lambda: self.primary.inbox, "missing boot")
        async with asyncio.timeout(2):
            while not any("302" in entry for entry in self.logs.messages):
                await asyncio.sleep(.01)
        self.assertEqual(len(self.primary.connections), 1)
        self.assertNotIn("Authorization", self.primary.connections[0].request.headers)
