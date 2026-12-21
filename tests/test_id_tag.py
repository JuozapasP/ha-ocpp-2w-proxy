"""ha_remote_start_id_tag rewrite and reverse mapping for HA remote starts."""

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
from id_tags import IdTagMapper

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

    async def test_queued_remote_start_cannot_claim_a_physical_swipe(self):
        await self._start(KNOWN_TAG)
        await self.primary.connections[0].send(json.dumps([2, "hold", "GetConfiguration", {}]))
        hold = await recv_json(self.charger)
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        # A second CALL from HA gets rejected while the first is queued.
        await self.ha.connections[0].send(json.dumps(
            [2, "repeat", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        self.assertEqual(await pop_csms(self.ha), [3, "repeat", {"status": "Rejected"}])
        swipe = [2, "physical", "Authorize", {"idTag": KNOWN_TAG}]
        await self.charger.send(json.dumps(swipe))
        self.assertEqual(await pop_csms(self.ha), swipe)
        self.assertEqual(await pop_csms(self.primary), swipe)
        await self.charger.send(json.dumps([3, hold[1], {}]))
        self.assertEqual((await recv_json(self.charger))[3]["idTag"], KNOWN_TAG)

    async def test_circle_link_denial_ends_reverse_mapping(self):
        await self._start(KNOWN_TAG)
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        remote = await recv_json(self.charger)
        # Some chargers send Authorize before answering RemoteStartTransaction.
        auth = [2, "auth", "Authorize", {"idTag": KNOWN_TAG}]
        await self.charger.send(json.dumps(auth))
        self.assertEqual(await pop_csms(self.primary), auth)
        self.assertEqual((await pop_csms(self.ha))[3]["idTag"], HA_TAG)
        denied = [3, "auth", {"idTagInfo": {"status": "Invalid"}}]
        await self.primary.connections[0].send(json.dumps(denied))
        self.assertEqual(await recv_json(self.charger), denied)
        await self.charger.send(json.dumps([3, remote[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "rs", {"status": "Accepted"}])
        swipe = [2, "physical", "Authorize", {"idTag": KNOWN_TAG}]
        await self.charger.send(json.dumps(swipe))
        self.assertEqual(await pop_csms(self.ha), swipe)

    async def test_reconnected_ha_does_not_inherit_pending_tag(self):
        await self._start(KNOWN_TAG)
        await self.ha.connections[0].send(json.dumps(
            [2, "rs", "RemoteStartTransaction", {"connectorId": 1, "idTag": HA_TAG}]
        ))
        remote = await recv_json(self.charger)
        await self.charger.send(json.dumps([3, remote[1], {"status": "Accepted"}]))
        self.assertEqual(await pop_csms(self.ha), [3, "rs", {"status": "Accepted"}])
        await self.ha.connections[0].close()
        await self.ha.wait_until(lambda: len(self.ha.connections) == 2, "HA reconnect")
        swipe = [2, "physical", "Authorize", {"idTag": KNOWN_TAG}]
        await self.charger.send(json.dumps(swipe))
        self.assertEqual(await pop_csms(self.ha), swipe)


class IdTagScopeTests(unittest.TestCase):
    def setUp(self):
        self.mapper = IdTagMapper(KNOWN_TAG)
        remote = [2, "remote", "RemoteStartTransaction", {"idTag": HA_TAG, "connectorId": 1}]
        self.mapper.on_remote_start(remote, primary=False)
        self.swipe = [2, "swipe", "Authorize", {"idTag": KNOWN_TAG}]
        self.start = [2, "start", "StartTransaction", {"idTag": KNOWN_TAG, "connectorId": 1}]
        self.stop = [2, "stop", "StopTransaction", {"idTag": KNOWN_TAG, "transactionId": PRIMARY_TX}]

    def test_only_matching_transaction_stop_maps_back_even_hours_later(self):
        other = [2, "other", "StartTransaction", {"idTag": KNOWN_TAG, "connectorId": 2}]
        self.assertIs(self.mapper.for_ha(other), other)
        self.assertEqual(self.mapper.for_ha(self.start)[3]["idTag"], HA_TAG)
        self.assertEqual(self.start[3]["idTag"], KNOWN_TAG)
        self.mapper.primary_reply([3, "start", {
            "idTagInfo": {"status": "Accepted"}, "transactionId": PRIMARY_TX,
        }])
        self.assertIs(self.mapper.for_ha(self.swipe), self.swipe)
        unrelated = [2, "stop2", "StopTransaction", {"idTag": KNOWN_TAG, "transactionId": 99}]
        self.assertIs(self.mapper.for_ha(unrelated), unrelated)
        with patch("id_tags.time.monotonic", return_value=float("inf")):
            self.assertEqual(self.mapper.for_ha(self.stop)[3]["idTag"], HA_TAG)
        self.assertIs(self.mapper.for_ha(self.stop), self.stop)

    def test_stop_with_different_rfid_is_preserved_and_closes_mapping(self):
        self.mapper.for_ha(self.start)
        self.mapper.primary_reply([3, "start", {
            "idTagInfo": {"status": "Accepted"}, "transactionId": PRIMARY_TX,
        }])
        physical_stop = [*self.stop[:3], dict(self.stop[3], idTag=PHYSICAL_TAG)]
        self.assertIs(self.mapper.for_ha(physical_stop), physical_stop)
        self.assertIs(self.mapper.for_ha(self.stop), self.stop)

    def test_second_swipe_before_start_is_not_claimed(self):
        self.assertEqual(self.mapper.for_ha(self.swipe)[3]["idTag"], HA_TAG)
        other = [2, "another", "Authorize", {"idTag": KNOWN_TAG}]
        self.assertIs(self.mapper.for_ha(other), other)
        self.mapper.primary_reply([3, "swipe", {"idTagInfo": {"status": "Accepted"}}])
        self.assertIs(self.mapper.for_ha(other), other)
        self.assertEqual(self.mapper.for_ha(self.start)[3]["idTag"], HA_TAG)

    def test_rejected_start_never_arms_stop_translation(self):
        self.mapper.for_ha(self.start)
        self.mapper.primary_reply([3, "start", {
            "idTagInfo": {"status": "Invalid"}, "transactionId": PRIMARY_TX,
        }])
        self.assertIs(self.mapper.for_ha(self.swipe), self.swipe)
        self.assertIs(self.mapper.for_ha(self.stop), self.stop)

    def test_error_on_authorization_drops_mapping(self):
        self.mapper.for_ha(self.swipe)
        self.mapper.primary_reply([4, "swipe", "InternalError", "Authorization failed", {}])
        self.assertIs(self.mapper.for_ha(self.start), self.start)

    def test_primary_remote_start_does_not_inherit_pending_mapping(self):
        remote = [2, "circle", "RemoteStartTransaction", {"idTag": KNOWN_TAG}]
        self.mapper.on_remote_start(remote, primary=True)
        self.assertEqual(remote[3]["idTag"], KNOWN_TAG)
        self.assertIs(self.mapper.for_ha(self.swipe), self.swipe)

    def test_timeout_must_match_wire_id(self):
        self.mapper.on_remote_start_result("old", None)
        self.assertEqual(self.mapper.for_ha(self.swipe)[3]["idTag"], HA_TAG)
        self.mapper.on_remote_start_result("remote", None)
        self.assertIs(self.mapper.for_ha(self.start), self.start)

    def test_unused_pending_mapping_expires(self):
        with patch("id_tags.time.monotonic", return_value=float("inf")):
            self.assertIs(self.mapper.for_ha(self.swipe), self.swipe)


if __name__ == "__main__":
    unittest.main()
