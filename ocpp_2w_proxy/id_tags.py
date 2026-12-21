"""Scope optional HA remote-start tag translation to one request and its transaction."""

import time
from dataclasses import dataclass

PENDING_START_TTL = 300


@dataclass
class PendingStart:
    wire_id: str
    ha_tag: str
    connector: int | None
    expires: float
    authorize_id: str | None = None
    authorized: bool = False
    start_id: str | None = None


class IdTagMapper:
    def __init__(self, configured: str):
        self.configured = configured
        # Authorize has no connectorId. Only one start can claim its response.
        self.pending: PendingStart | None = None
        self.active: dict[int, tuple[int, str]] = {}  # connector -> (primary tx, HA tag)

    def clear(self) -> None:
        self.pending = None
        self.active.clear()

    def on_remote_start(self, frame: list, *, primary: bool) -> None:
        """Called only at dispatch, after the queue assigns a unique wire ID."""
        if not self.configured or frame[2] != "RemoteStartTransaction":
            return
        self.pending = None
        if primary:
            return
        tag = frame[3].get("idTag")
        connector = frame[3].get("connectorId")
        if not isinstance(tag, str) or not tag or len(tag) > 20:
            return
        if connector is not None and (type(connector) is not int or connector < 0):
            return
        self.pending = PendingStart(
            frame[1], tag, connector or None, time.monotonic() + PENDING_START_TTL
        )
        frame[3] = dict(frame[3], idTag=self.configured)

    def on_remote_start_result(self, wire_id: str, status: str | None) -> None:
        if self.pending and self.pending.wire_id == wire_id and status != "Accepted":
            self.pending = None

    def for_ha(self, frame: list) -> list:
        """Return a separate HA copy. Never edit a charger frame bound for Circle Link."""
        if not self.configured or frame[0] != 2:
            return frame
        _, call_id, action, body = frame
        matches = body.get("idTag") == self.configured
        if action == "StopTransaction":
            tx = body.get("transactionId")
            for connector, (tx_id, tag) in self.active.items():
                if type(tx) is int and tx == tx_id:
                    del self.active[connector]
                    return [*frame[:3], dict(body, idTag=tag)] if matches else frame
            return frame

        pending = self.pending
        if pending and time.monotonic() >= pending.expires:
            self.pending = pending = None
        if action == "StartTransaction":
            connector = body.get("connectorId")
            if type(connector) is not int or not 1 <= connector <= 255:
                return frame
            self.active.pop(connector, None)
            if not pending or pending.connector not in (None, connector):
                return frame
            if not matches or (pending.start_id and pending.start_id != call_id):
                self.pending = None
                return frame
            pending.connector = connector
            pending.start_id = call_id
        elif action == "Authorize" and pending and not pending.start_id and matches:
            # A second swipe can't be tied to the same RemoteStart request.
            if pending.authorized or pending.authorize_id not in (None, call_id):
                return frame
            pending.authorize_id = call_id
        else:
            return frame
        return [*frame[:3], dict(body, idTag=pending.ha_tag)]

    def primary_reply(self, frame: list) -> None:
        """Retain the HA tag solely for the accepted transaction's eventual stop."""
        pending = self.pending
        if not pending or frame[1] not in (pending.authorize_id, pending.start_id):
            return
        body = frame[2] if frame[0] == 3 else {}
        info = body.get("idTagInfo")
        if not isinstance(info, dict) or info.get("status") != "Accepted":
            self.pending = None
        elif frame[1] == pending.start_id:
            tx_id = body.get("transactionId")
            if type(tx_id) is int and pending.connector is not None:
                self.active[pending.connector] = (tx_id, pending.ha_tag)
            self.pending = None
        else:
            pending.authorize_id = None
            pending.authorized = True
