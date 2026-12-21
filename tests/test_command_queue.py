"""CSMS→charger CALL serialization: one in flight, primary priority, bounds, timeout."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_proxy import (
    SECONDARY_ID,
    Capture,
    Csms,
    charger_connect,
    free_port,
    load_runtime,
    start_proxy,
    stop_proxy,
    write_runtime_ini,
)


async def recv_json(socket, timeout=2):
    return json.loads(await asyncio.wait_for(socket.recv(), timeout))


async def pop_csms(csms, timeout=2):
    await csms.wait_until(lambda: csms.inbox, "missing CSMS message", timeout=timeout)
    return json.loads(csms.inbox.pop(0))


async def remote_start(csms, call_id):
    await csms.connections[-1].send(json.dumps(
        [2, call_id, "RemoteStartTransaction", {"connectorId": 1, "idTag": call_id}]
    ))


class CommandQueueTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self, *, command_timeout=0.4, command_queue_size=10):
        self.module, render = load_runtime()
        self.primary, self.ha = Csms(), Csms()
        primary_port = await self.primary.start()
        self.addAsyncCleanup(self.primary.stop)
        ha_port = await self.ha.start()
        self.addAsyncCleanup(self.ha.stop)
        self.listen = free_port()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        ini = write_runtime_ini(
            render,
            Path(directory),
            self.listen,
            f"ws://127.0.0.1:{primary_port}/",
            f"ws://127.0.0.1:{ha_port}/",
            None,
            command_timeout=command_timeout,
            command_queue_size=command_queue_size,
        )
        task = await start_proxy(self.module, ini, Capture())
        self.addAsyncCleanup(stop_proxy, self.module, task)
        self.charger = await charger_connect(self.listen, SECONDARY_ID)
        self.addAsyncCleanup(self.charger.close)
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda b=backend: b.connections, "backend connect")

    async def test_max_one_in_flight_and_primary_priority(self):
        await self._start()
        # Fill the in-flight slot with a secondary command.
        await self.ha.connections[0].send(json.dumps([2, "ha1", "GetConfiguration", {}]))
        first = await recv_json(self.charger)
        self.assertEqual(first[2], "GetConfiguration")

        # Queue another secondary, then a primary — primary must dequeue first.
        await self.ha.connections[0].send(json.dumps([2, "ha2", "ChangeAvailability", {
            "connectorId": 0, "type": "Operative",
        }]))
        await self.primary.connections[0].send(json.dumps(
            [2, "pri", "Reset", {"type": "Soft"}]
        ))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.charger.recv(), timeout=0.15)

        await self.charger.send(json.dumps([3, first[1], {}]))
        self.assertEqual(await pop_csms(self.ha), [3, "ha1", {}])

        second = await recv_json(self.charger)
        self.assertEqual(second[2], "Reset")
        await self.charger.send(json.dumps([3, second[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.primary), [3, "pri", {"status": "Accepted"}])

        third = await recv_json(self.charger)
        self.assertEqual(third[2], "ChangeAvailability")
        await self.charger.send(json.dumps([3, third[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "ha2", {"status": "Accepted"}])

    async def test_queue_overflow_returns_call_error(self):
        await self._start(command_queue_size=2)
        await self.ha.connections[0].send(json.dumps([2, "hold", "GetConfiguration", {}]))
        held = await recv_json(self.charger)
        # Two waiting slots; a third queued CALL must be rejected.
        await self.ha.connections[0].send(json.dumps([2, "q1", "GetConfiguration", {}]))
        await self.ha.connections[0].send(json.dumps([2, "q2", "GetConfiguration", {}]))
        await self.ha.connections[0].send(json.dumps([2, "q3", "GetConfiguration", {}]))
        overflow = await pop_csms(self.ha)
        self.assertEqual(overflow[0], 4)
        self.assertEqual(overflow[1], "q3")
        self.assertEqual(overflow[2], "InternalError")
        self.assertIn("queue", overflow[3].lower())

        await self.charger.send(json.dumps([3, held[1], {}]))
        self.assertEqual(await pop_csms(self.ha), [3, "hold", {}])
        for call_id in ("q1", "q2"):
            nxt = await recv_json(self.charger)
            self.assertEqual(nxt[2], "GetConfiguration")
            await self.charger.send(json.dumps([3, nxt[1], {}]))
            self.assertEqual(await pop_csms(self.ha), [3, call_id, {}])

    async def test_timeout_advances_queue(self):
        await self._start(command_timeout=0.25)
        await self.ha.connections[0].send(json.dumps([2, "slow", "GetConfiguration", {}]))
        stuck = await recv_json(self.charger)
        await self.primary.connections[0].send(json.dumps(
            [2, "next", "Reset", {"type": "Soft"}]
        ))
        error = await pop_csms(self.ha, timeout=2)
        self.assertEqual(error[0], 4)
        self.assertEqual(error[1], "slow")
        self.assertEqual(error[2], "InternalError")
        self.assertIn("timeout", error[3].lower())

        nxt = await recv_json(self.charger)
        self.assertEqual(nxt[2], "Reset")
        self.assertNotEqual(nxt[1], stuck[1])
        await self.charger.send(json.dumps([3, nxt[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.primary), [3, "next", {"status": "Accepted"}])

    async def test_ha_disconnect_keeps_charger_busy_until_original_timeout(self):
        await self._start(command_timeout=0.8)
        await self.ha.connections[0].send(json.dumps([2, "gone", "GetConfiguration", {}]))
        old = await recv_json(self.charger)
        await self.ha.connections[0].close()
        await self.primary.connections[0].send(json.dumps([2, "next", "Reset", {"type": "Soft"}]))
        with self.assertRaises(asyncio.TimeoutError):
            await recv_json(self.charger, timeout=0.1)
        await self.ha.wait_until(lambda: len(self.ha.connections) == 2, "HA reconnect")
        new = await recv_json(self.charger)
        self.assertEqual(new[2], "Reset")
        await self.charger.send(json.dumps([3, old[1], {"stale": True}]))
        await self.charger.send(json.dumps([3, new[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.primary), [3, "next", {"status": "Accepted"}])
        # A new HA socket must receive neither the timeout nor the late reply.
        await self.charger.send(json.dumps([2, "hb", "Heartbeat", {}]))
        self.assertEqual(await pop_csms(self.ha), [2, "hb", "Heartbeat", {}])

    async def test_primary_displaces_last_ha_command_from_full_queue(self):
        await self._start(command_queue_size=2, command_timeout=2)
        await self.ha.connections[0].send(json.dumps([2, "busy", "GetConfiguration", {}]))
        first = await recv_json(self.charger)
        await self.ha.connections[0].send(json.dumps([2, "waiting", "GetConfiguration", {}]))
        await remote_start(self.ha, "evicted")
        # Ensure both waiting slots are occupied before the other socket sends.
        await self.ha.connections[0].send(json.dumps([2, "over", "GetConfiguration", {}]))
        self.assertEqual((await pop_csms(self.ha))[:3], [4, "over", "InternalError"])
        await remote_start(self.primary, "priority")
        self.assertEqual(
            await pop_csms(self.ha), [4, "evicted", "InternalError", "Command queue full", {}]
        )
        await self.charger.send(json.dumps([3, first[1], {}]))
        self.assertEqual(await pop_csms(self.ha), [3, "busy", {}])
        second = await recv_json(self.charger)
        self.assertEqual(
            second[2:], ["RemoteStartTransaction", {"connectorId": 1, "idTag": "priority"}]
        )
        await self.charger.send(json.dumps([3, second[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.primary), [3, "priority", {"status": "Accepted"}])
        third = await recv_json(self.charger)
        self.assertEqual(third[2], "GetConfiguration")
        await self.charger.send(json.dumps([3, third[1], {}]))
        self.assertEqual(await pop_csms(self.ha), [3, "waiting", {}])

    async def test_expired_ha_start_is_never_dispatched(self):
        await self._start(command_timeout=0.3)
        await self.primary.connections[0].send(json.dumps([2, "hold", "GetConfiguration", {}]))
        await recv_json(self.charger)
        await self.primary.connections[0].send(json.dumps([2, "ahead", "GetConfiguration", {}]))
        await remote_start(self.ha, "stale")
        await remote_start(self.ha, "retry")
        self.assertEqual(await pop_csms(self.ha), [3, "retry", {"status": "Rejected"}])
        # Hold the charger for two full response windows. A queued start has
        # only one window from submission, even when the primary takes priority.
        for call_id in ("hold", "ahead"):
            self.assertEqual((await pop_csms(self.primary))[:3], [4, call_id, "InternalError"])
            if call_id == "hold":
                self.assertEqual((await recv_json(self.charger))[2], "GetConfiguration")
        self.assertEqual(
            await pop_csms(self.ha), [4, "stale", "InternalError", "Command expired in queue", {}]
        )
        with self.assertRaises(asyncio.TimeoutError):
            await recv_json(self.charger, timeout=0.1)

    async def test_ha_start_burst_and_cooldown_do_not_block_primary(self):
        await self._start(command_timeout=2)
        # Advance only the proxy's clock. Leave the event loop's timers alone.
        with patch.object(self.module, "time") as clock:
            clock.monotonic.return_value = 100.0
            await remote_start(self.ha, "first")
            first = await recv_json(self.charger)
            self.assertEqual(first[3]["idTag"], "first")
            for number in range(12):
                await remote_start(self.ha, f"retry-{number}")
            for number in range(12):
                self.assertEqual(
                    await pop_csms(self.ha), [3, f"retry-{number}", {"status": "Rejected"}]
                )
            # The 30s cooldown starts at dispatch, even with a delayed rejection.
            clock.monotonic.return_value = 101.5
            await self.charger.send(json.dumps([3, first[1], {"status": "Rejected"}]))
            self.assertEqual(await pop_csms(self.ha), [3, "first", {"status": "Rejected"}])
            clock.monotonic.return_value = 129.0
            await remote_start(self.ha, "early")
            self.assertEqual(await pop_csms(self.ha), [3, "early", {"status": "Rejected"}])
            await remote_start(self.primary, "cloud")
            cloud = await recv_json(self.charger)
            self.assertEqual(cloud[3]["idTag"], "cloud")
            await self.charger.send(json.dumps([3, cloud[1], {"status": "Rejected"}]))
            self.assertEqual(await pop_csms(self.primary), [3, "cloud", {"status": "Rejected"}])
            clock.monotonic.return_value = 131.0
            await remote_start(self.ha, "later")
            later = await recv_json(self.charger)
            self.assertEqual(later[3]["idTag"], "later")
            await self.charger.send(json.dumps([3, later[1], {"status": "Accepted"}]))
            self.assertEqual(await pop_csms(self.ha), [3, "later", {"status": "Accepted"}])

    async def test_active_session_blocks_ha_until_connector_returns_to_idle(self):
        await self._start()
        await self.charger.send(json.dumps([2, "start", "StartTransaction", {
            "idTag": "test", "connectorId": 1, "meterStart": 0, "timestamp": "2025-01-03T09:00:00Z",
        }]))
        for backend, transaction_id in ((self.ha, 123), (self.primary, 456)):
            self.assertEqual((await pop_csms(backend))[1], "start")
            await backend.connections[0].send(json.dumps([3, "start", {
                "transactionId": transaction_id, "idTagInfo": {"status": "Accepted"},
            }]))
        await recv_json(self.charger)
        await remote_start(self.ha, "duplicate")
        self.assertEqual(await pop_csms(self.ha), [3, "duplicate", {"status": "Rejected"}])
        # A missing StopTransaction must not block HA forever.
        await self.charger.send(json.dumps([2, "idle", "StatusNotification", {
            "connectorId": 1, "status": "Available", "errorCode": "NoError",
        }]))
        self.assertEqual((await pop_csms(self.ha))[1], "idle")
        await remote_start(self.ha, "next")
        self.assertEqual((await recv_json(self.charger))[3]["idTag"], "next")

    async def test_charger_to_csms_unblocked_while_command_in_flight(self):
        await self._start()
        await self.ha.connections[0].send(json.dumps([2, "cmd", "GetConfiguration", {}]))
        cmd = await recv_json(self.charger)

        heartbeat = [2, "hb", "Heartbeat", {}]
        await self.charger.send(json.dumps(heartbeat))
        self.assertEqual(await pop_csms(self.primary), heartbeat)
        self.assertEqual(await pop_csms(self.ha), heartbeat)
        reply = [3, "hb", {"currentTime": "2025-01-03T10:00:00Z"}]
        await self.primary.connections[0].send(json.dumps(reply))
        self.assertEqual(await recv_json(self.charger), reply)

        auth = [2, "auth", "Authorize", {"idTag": "PHYSICALRFID001"}]
        await self.charger.send(json.dumps(auth))
        self.assertEqual(await pop_csms(self.primary), auth)
        self.assertEqual(await pop_csms(self.ha), auth)

        # In-flight CSMS command still waiting for its reply.
        await self.charger.send(json.dumps([3, cmd[1], {}]))
        self.assertEqual(await pop_csms(self.ha), [3, "cmd", {}])

    async def test_disconnect_discards_queued_and_in_flight(self):
        await self._start(command_timeout=5)
        await self.ha.connections[0].send(json.dumps([2, "hold", "GetConfiguration", {}]))
        await recv_json(self.charger)
        await self.ha.connections[0].send(json.dumps([2, "queued", "GetConfiguration", {}]))
        await asyncio.sleep(0.1)

        await self.charger.close()
        # Replacement charger starts a fresh session; stale queued CALLs must not appear.
        self.charger = await charger_connect(self.listen, SECONDARY_ID)
        self.addAsyncCleanup(self.charger.close)
        for backend in (self.primary, self.ha):
            await backend.wait_until(
                lambda b=backend: len(b.connections) >= 2, "backends after reconnect"
            )
        await self.primary.connections[-1].send(json.dumps(
            [2, "fresh", "Reset", {"type": "Soft"}]
        ))
        fresh = await recv_json(self.charger)
        self.assertEqual(fresh[2], "Reset")
        await self.charger.send(json.dumps([3, fresh[1], {"status": "Accepted"}]))
        self.assertEqual(
            await pop_csms(self.primary),
            [3, "fresh", {"status": "Accepted"}],
        )


if __name__ == "__main__":
    unittest.main()
