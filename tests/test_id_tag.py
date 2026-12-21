"""ha_remote_start_id_tag rewrite and reverse mapping for HA remote starts."""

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

# Synthetic tags only — never real Circle Link / RFID values.
HA_TAG = "haRandomTag00001"
KNOWN_TAG = "KNOWNTESTTAG01"
PHYSICAL_TAG = "PHYSICALRFID001"
PRIMARY_TX = 501
HA_TX = 9001


async def recv_json(socket, timeout=2):
    return json.loads(await asyncio.wait_for(socket.recv(), timeout))


async def pop_csms(csms, timeout=2):
    await csms.wait_until(lambda: csms.inbox, "missing CSMS message", timeout=timeout)
    return json.loads(csms.inbox.pop(0))


class IdTagTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self, tag: str = ""):
        self.module, render = load_runtime()
        self.primary, self.ha = Csms(), Csms()
        primary_port = await self.primary.start()
        self.addAsyncCleanup(self.primary.stop)
        ha_port = await self.ha.start()
        self.addAsyncCleanup(self.ha.stop)
        listen = free_port()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        ini = write_runtime_ini(
            render,
            Path(directory),
            listen,
            f"ws://127.0.0.1:{primary_port}/",
            f"ws://127.0.0.1:{ha_port}/",
            None,
            ha_remote_start_id_tag=tag,
            command_timeout=0.5,
        )
        task = await start_proxy(self.module, ini, Capture())
        self.addAsyncCleanup(stop_proxy, self.module, task)
        self.charger = await charger_connect(listen, SECONDARY_ID)
        self.addAsyncCleanup(self.charger.close)
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda b=backend: b.connections, "backend connect")

    async def test_disabled_forwards_ha_id_tag_verbatim(self):
        await self._start("")
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        seen = await recv_json(self.charger)
        self.assertEqual(seen[2], "RemoteStartTransaction")
        self.assertEqual(seen[3]["idTag"], HA_TAG)
        await self.charger.send(json.dumps([3, seen[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "rs", {"status": "Accepted"}])

        auth = [2, "auth", "Authorize", {"idTag": HA_TAG}]
        await self.charger.send(json.dumps(auth))
        self.assertEqual(await pop_csms(self.primary), auth)
        self.assertEqual(await pop_csms(self.ha), auth)

    async def test_enabled_rewrites_secondary_remote_start_and_maps_back(self):
        await self._start(KNOWN_TAG)
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        remote = await recv_json(self.charger)
        self.assertEqual(remote[2], "RemoteStartTransaction")
        self.assertEqual(remote[3]["idTag"], KNOWN_TAG)
        self.assertNotEqual(remote[3]["idTag"], HA_TAG)
        await self.charger.send(json.dumps([3, remote[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "rs", {"status": "Accepted"}])

        await self.charger.send(json.dumps([2, "auth", "Authorize", {"idTag": KNOWN_TAG}]))
        self.assertEqual(
            await pop_csms(self.primary),
            [2, "auth", "Authorize", {"idTag": KNOWN_TAG}],
        )
        self.assertEqual(
            await pop_csms(self.ha),
            [2, "auth", "Authorize", {"idTag": HA_TAG}],
        )
        await self.primary.connections[0].send(json.dumps(
            [3, "auth", {"idTagInfo": {"status": "Accepted"}}]
        ))
        self.assertEqual(
            await recv_json(self.charger),
            [3, "auth", {"idTagInfo": {"status": "Accepted"}}],
        )

        start = {
            "connectorId": 1,
            "idTag": KNOWN_TAG,
            "meterStart": 0,
            "timestamp": "2025-01-03T09:00:00Z",
        }
        await self.charger.send(json.dumps([2, "start", "StartTransaction", start]))
        self.assertEqual(
            await pop_csms(self.primary),
            [2, "start", "StartTransaction", start],
        )
        self.assertEqual(
            await pop_csms(self.ha),
            [2, "start", "StartTransaction", dict(start, idTag=HA_TAG)],
        )
        await self.primary.connections[0].send(json.dumps(
            [3, "start", {"idTagInfo": {"status": "Accepted"}, "transactionId": PRIMARY_TX}]
        ))
        self.assertEqual(
            await recv_json(self.charger),
            [3, "start", {"idTagInfo": {"status": "Accepted"}, "transactionId": PRIMARY_TX}],
        )
        await self.ha.connections[0].send(json.dumps(
            [3, "start", {"idTagInfo": {"status": "Accepted"}, "transactionId": HA_TX}]
        ))

        stop = {
            "transactionId": PRIMARY_TX,
            "idTag": KNOWN_TAG,
            "meterStop": 100,
            "timestamp": "2025-01-03T09:30:00Z",
        }
        await self.charger.send(json.dumps([2, "stop", "StopTransaction", stop]))
        self.assertEqual(await pop_csms(self.primary), [2, "stop", "StopTransaction", stop])
        mirrored = await pop_csms(self.ha)
        self.assertEqual(mirrored[2], "StopTransaction")
        self.assertEqual(mirrored[3]["idTag"], HA_TAG)
        self.assertEqual(mirrored[3]["transactionId"], HA_TX)

        # Mapping cleared after stop: a later Authorize with the known tag is not rewritten.
        await self.charger.send(json.dumps([2, "auth2", "Authorize", {"idTag": KNOWN_TAG}]))
        self.assertEqual(
            await pop_csms(self.ha),
            [2, "auth2", "Authorize", {"idTag": KNOWN_TAG}],
        )

    async def test_primary_remote_start_and_physical_tag_untouched(self):
        await self._start(KNOWN_TAG)
        await self.primary.connections[0].send(json.dumps(
            [2, "prs", "RemoteStartTransaction", {"connectorId": 1, "idTag": "PRIMARYTAG01"}]
        ))
        seen = await recv_json(self.charger)
        self.assertEqual(seen[3]["idTag"], "PRIMARYTAG01")
        await self.charger.send(json.dumps([3, seen[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.primary), [3, "prs", {"status": "Accepted"}])

        physical = [2, "swipe", "Authorize", {"idTag": PHYSICAL_TAG}]
        await self.charger.send(json.dumps(physical))
        self.assertEqual(await pop_csms(self.primary), physical)
        self.assertEqual(await pop_csms(self.ha), physical)

    async def test_rejected_remote_start_clears_mapping(self):
        await self._start(KNOWN_TAG)
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        remote = await recv_json(self.charger)
        self.assertEqual(remote[3]["idTag"], KNOWN_TAG)
        await self.charger.send(json.dumps([3, remote[1], {"status": "Rejected"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "rs", {"status": "Rejected"}])

        await self.charger.send(json.dumps([2, "auth", "Authorize", {"idTag": KNOWN_TAG}]))
        self.assertEqual(
            await pop_csms(self.ha),
            [2, "auth", "Authorize", {"idTag": KNOWN_TAG}],
        )


if __name__ == "__main__":
    unittest.main()
