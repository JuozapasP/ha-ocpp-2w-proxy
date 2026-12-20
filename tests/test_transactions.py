"""Exercise OCPP 1.6 transaction IDs across three real WebSocket connections."""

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


PRIMARY_TX = 473
HA_TX = 1723456789
START = {
    "connectorId": 1,
    "meterStart": 1000,
    "idTag": "test-tag",
    "timestamp": "2025-01-03T08:00:00Z",
}
METER = {
    "transactionId": PRIMARY_TX,
    "connectorId": 1,
    "meterValue": [
        {"timestamp": "2025-01-03T08:10:00Z", "sampledValue": [{"value": "1500"}]},
    ],
}
STOP = {
    "transactionId": PRIMARY_TX,
    "meterStop": 1900,
    "timestamp": "2025-01-03T08:20:00Z",
}


def accepted(call_id, transaction_id):
    return [3, call_id, {"idTagInfo": {"status": "Accepted"}, "transactionId": transaction_id}]


async def receive(csms):
    await csms.wait_until(lambda: csms.inbox, "missing OCPP message")
    return json.loads(csms.inbox.pop(0))


class TransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        module, render = load_runtime()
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
            log_level="warning",
        )
        task = await start_proxy(module, ini, Capture())
        self.addAsyncCleanup(stop_proxy, module, task)
        self.server, self.ini, self.listen = task[0], ini, listen
        self.charger = await charger_connect(listen, SECONDARY_ID)
        self.addAsyncCleanup(self.charger.close)
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda b=backend: b.connections, "backend did not connect")

    async def expect_charger(self, expected):
        actual = json.loads(await asyncio.wait_for(self.charger.recv(), timeout=2))
        self.assertEqual(actual, expected)

    async def command(self, action, payload, expected_payload, response):
        call_id = f"ha-{action}"
        await self.ha.connections[-1].send(json.dumps([2, call_id, action, payload]))
        command = json.loads(await asyncio.wait_for(self.charger.recv(), timeout=2))
        self.assertEqual(command, [2, command[1], action, expected_payload])
        await self.charger.send(json.dumps([3, command[1], response]))
        self.assertEqual(await receive(self.ha), [3, call_id, response])

    async def start(self, call_id="start"):
        call = [2, call_id, "StartTransaction", START]
        await self.charger.send(json.dumps(call))
        self.assertEqual(await receive(self.primary), call)
        self.assertEqual(await receive(self.ha), call)

    async def confirm_primary(self, call_id="start"):
        reply = accepted(call_id, PRIMARY_TX)
        await self.primary.connections[0].send(json.dumps(reply))
        await self.expect_charger(reply)

    async def send_measurement(self, call_id, action, payload):
        call = [2, call_id, action, payload]
        await self.charger.send(json.dumps(call))
        self.assertEqual(await receive(self.primary), call)
        await self.primary.connections[0].send(json.dumps([3, call_id, {}]))
        await self.expect_charger([3, call_id, {}])

    async def test_primary_first_with_meter_before_ha_reply(self):
        await self.start()
        await self.confirm_primary()
        # Circle Link and the charger must keep working while HA assigns its ID.
        await self.send_measurement("meter", "MeterValues", METER)
        await self.ha.connections[-1].send(json.dumps(accepted("start", HA_TX)))
        self.assertEqual(
            await receive(self.ha), [2, "meter", "MeterValues", dict(METER, transactionId=HA_TX)]
        )
        await self.ha.connections[-1].send(json.dumps([3, "meter", {}]))
        await self.send_measurement("stop", "StopTransaction", STOP)
        self.assertEqual(
            await receive(self.ha), [2, "stop", "StopTransaction", dict(STOP, transactionId=HA_TX)]
        )

    async def test_ha_first_with_smart_charging_and_remote_stop(self):
        await self.start()
        await self.ha.connections[-1].send(json.dumps(accepted("start", HA_TX)))
        # Round trip on the same socket establishes the order without a sleep.
        await self.command("GetConfiguration", {}, {}, {})
        await self.confirm_primary()
        profile = {
            "chargingProfileId": 8,
            "stackLevel": 1,
            "chargingProfilePurpose": "TxProfile",
            "chargingProfileKind": "Relative",
            "transactionId": HA_TX,
            "chargingSchedule": {
                "chargingRateUnit": "A",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 16}],
            },
        }
        await self.command(
            "SetChargingProfile",
            {"connectorId": 1, "csChargingProfiles": profile},
            {"connectorId": 1, "csChargingProfiles": dict(profile, transactionId=PRIMARY_TX)},
            {"status": "Accepted"},
        )
        await self.command(
            "RemoteStopTransaction",
            {"transactionId": HA_TX},
            {"transactionId": PRIMARY_TX},
            {"status": "Accepted"},
        )
        await self.send_measurement("stop", "StopTransaction", STOP)
        self.assertEqual(
            await receive(self.ha), [2, "stop", "StopTransaction", dict(STOP, transactionId=HA_TX)]
        )

    async def test_rejected_new_start_does_not_reuse_previous_ha_id(self):
        await self.start()
        await self.ha.connections[-1].send(json.dumps(accepted("start", HA_TX)))
        await self.confirm_primary()
        await self.send_measurement("stop", "StopTransaction", STOP)
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)
        await self.ha.connections[-1].send(json.dumps([3, "stop", {}]))

        await self.start("next")
        await self.confirm_primary("next")
        rejected = [3, "next", {"idTagInfo": {"status": "Invalid"}, "transactionId": 0}]
        await self.ha.connections[-1].send(json.dumps(rejected))
        await self.send_measurement("meter", "MeterValues", METER)
        self.assertEqual(await receive(self.ha), [2, "meter", "MeterValues", METER])

    async def test_ha_start_error_releases_early_stop_without_translation(self):
        await self.start()
        await self.confirm_primary()
        await self.send_measurement("stop", "StopTransaction", STOP)
        await self.ha.connections[-1].send(json.dumps([4, "start", "InternalError", "failed", {}]))
        self.assertEqual(await receive(self.ha), [2, "stop", "StopTransaction", STOP])
        # A secondary error must never surface as the answer to a later call.
        await self.charger.send(json.dumps([2, "hb", "Heartbeat", {}]))
        self.assertEqual(await receive(self.primary), [2, "hb", "Heartbeat", {}])
        reply = [3, "hb", {"currentTime": "2025-01-03T08:20:01Z"}]
        await self.primary.connections[0].send(json.dumps(reply))
        await self.expect_charger(reply)

    async def test_restart_retains_only_the_active_pair(self):
        await self.start()
        await self.ha.connections[0].send(json.dumps(accepted("start", HA_TX)))
        await self.confirm_primary()
        await self.send_measurement("meter", "MeterValues", METER)
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)
        self.server.close()
        await self.server.wait_closed()
        state = self.ini.with_name("transactions.json")
        self.assertNotIn(START["idTag"], state.read_text())
        self.assertEqual(json.loads(state.read_text())["active"], [[1, PRIMARY_TX, HA_TX]])

        module, _ = load_runtime()
        task = await start_proxy(module, self.ini, Capture())
        self.addAsyncCleanup(stop_proxy, module, task)
        self.charger = await charger_connect(self.listen, SECONDARY_ID)
        self.addAsyncCleanup(self.charger.close)
        for backend in (self.primary, self.ha):
            await backend.wait_until(lambda: len(backend.connections) == 2, "restart")
        await self.command("RemoteStopTransaction", {"transactionId": HA_TX},
                           {"transactionId": PRIMARY_TX}, {"status": "Accepted"})
        await self.charger.send(json.dumps([2, "stop", "StopTransaction", STOP]))
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)
        self.assertEqual(json.loads(state.read_text())["active"], [])

    async def test_ha_disconnect_before_primary_confirmation(self):
        await self.start()
        await self.ha.connections[0].send(json.dumps(accepted("start", HA_TX)))
        await self.ha.connections[0].close()
        await self.ha.wait_until(lambda: len(self.ha.connections) == 2, "HA reconnect")
        await self.confirm_primary()
        await self.send_measurement("meter", "MeterValues", METER)
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)

    async def test_closing_meter_and_stale_stop(self):
        await self.start()
        await self.ha.connections[0].send(json.dumps(accepted("start", HA_TX)))
        await self.confirm_primary()
        await self.send_measurement("stop", "StopTransaction", STOP)
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)
        await self.send_measurement("final", "MeterValues", METER)
        self.assertEqual((await receive(self.ha))[3]["transactionId"], HA_TX)
        await self.ha.connections[0].send(
            json.dumps([2, "late", "RemoteStopTransaction", {"transactionId": HA_TX}])
        )
        self.assertEqual(await receive(self.ha), [3, "late", {"status": "Rejected"}])
