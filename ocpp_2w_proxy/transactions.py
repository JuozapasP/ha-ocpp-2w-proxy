"""Translate OCPP 1.6 transaction IDs between the primary CSMS and HA."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("proxy")


@dataclass
class Transaction:
    start_id: str | None
    primary: int | None = None
    secondary: int | None = None
    stopped: bool = False
    ha_answered: asyncio.Event = field(default_factory=asyncio.Event)

    async def for_ha(self, frame: list) -> list:
        """Only HA's writer waits for its StartTransaction confirmation."""
        try:
            async with asyncio.timeout(10):
                await self.ha_answered.wait()
        except TimeoutError:
            logger.warning("HA did not confirm StartTransaction in time")
            self.ha_answered.set()
        if self.secondary is None:
            return frame
        return [*frame[:3], dict(frame[3], transactionId=self.secondary)]


class Transactions:
    def __init__(self, path: Path | None, scope: str):
        # Keep the last pair per connector in memory after StopTransaction.
        # Some chargers send a final Transaction.End sample after the stop.
        self.connectors: dict[int, Transaction] = {}
        self.path = path
        self.scope = scope
        if path:
            self._restore()

    def _restore(self):
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state["scope"] != self.scope:
                return
            for number, primary, secondary in state["active"]:
                if not all(type(v) is int for v in (number, primary, secondary)) or not 1 <= number <= 255:
                    raise ValueError("invalid mapping")
                tx = Transaction(None, primary, secondary)
                tx.ha_answered.set()
                self.connectors[number] = tx
            if self.connectors:
                logger.info("Restored active transaction mappings")
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError):
            self.connectors.clear()
            logger.warning("Cannot restore transaction mappings, starting without them")

    def _save(self):
        """Atomically save only active ID pairs, never idTags or OCPP messages."""
        if not self.path:
            return
        pairs = [
            [number, tx.primary, tx.secondary]
            for number, tx in self.connectors.items()
            if tx.primary is not None and tx.secondary is not None and not tx.stopped
        ]
        try:
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps({"scope": self.scope, "active": pairs}), encoding="utf-8")
            temp.replace(self.path)
        except OSError:
            logger.warning("Cannot save transaction mappings for the next restart")

    def charger_call(self, frame: list) -> Transaction | None:
        _, call_id, action, body = frame
        connector = body.get("connectorId")
        if action == "StatusNotification" and body.get("status") == "Available":
            # A stop can occur while the proxy is offline. A fresh idle
            # connector must not be locked out by a restored transaction.
            if type(connector) is int and (tx := self.connectors.get(connector)):
                if not tx.stopped:
                    tx.stopped = True
                    tx.start_id = None
                    tx.ha_answered.set()
                    self._save()
        elif action == "StartTransaction":
            if type(connector) is int and 1 <= connector <= 255:
                old = self.connectors.get(connector)
                self.connectors[connector] = Transaction(call_id)
                if old and not old.stopped:
                    self._save()
        elif action in ("MeterValues", "StopTransaction"):
            tx_id = body.get("transactionId")
            if type(tx_id) is int:
                for number, tx in self.connectors.items():
                    if tx.primary != tx_id:
                        continue
                    if action == "StopTransaction":
                        tx.stopped = True
                        self._save()
                    elif connector not in (0, number):
                        continue
                    return tx
        return None

    def reply(self, frame: list, *, primary: bool):
        for tx in self.connectors.values():
            if tx.start_id != frame[1]:
                continue
            body = frame[2] if frame[0] == 3 else {}
            info = body.get("idTagInfo", {})
            value = body.get("transactionId")
            if (not isinstance(info, dict) or info.get("status") != "Accepted"
                    or type(value) is not int):
                # Don't associate an invalid or rejected transaction (e.g. HA
                # returns zero on an unknown tag) with a real charging session.
                logger.warning("%s didn't accept StartTransaction", "Primary" if primary else "HA")
                tx.start_id = None
                tx.ha_answered.set()
                return
            if primary:
                tx.primary = value
            else:
                tx.secondary = value
                tx.ha_answered.set()
            if tx.primary is not None and tx.secondary is not None:
                tx.start_id = None
                self._save()
            return

    def disconnected(self, *, secondary_only=False):
        for tx in self.connectors.values():
            # HA may have replied first and disconnected while Circle Link
            # was still processing the start. Its answer remains valid.
            if secondary_only and tx.secondary is not None:
                continue
            tx.start_id = None
            tx.ha_answered.set()

    def translate_command(self, frame: list) -> bool:
        """Rewrite HA commands in place. Don't guess during an incomplete start."""
        action, body = frame[2:]
        if action == "SetChargingProfile":
            body = body.get("csChargingProfiles")
        elif action != "RemoteStopTransaction":
            return True
        if not isinstance(body, dict) or type(body.get("transactionId")) is not int:
            return True
        for tx in self.connectors.values():
            if tx.secondary == body["transactionId"]:
                if tx.primary is None or tx.stopped:
                    return False
                body["transactionId"] = tx.primary
                break
        # If HA missed the start, it can adopt the primary ID from MeterValues.
        return True
