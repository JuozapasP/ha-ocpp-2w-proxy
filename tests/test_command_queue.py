"""CSMS→charger CALL serialization: one in flight, primary priority, bounds, timeout."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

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
