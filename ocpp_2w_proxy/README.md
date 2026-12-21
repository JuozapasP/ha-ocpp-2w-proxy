# OCPP Two-Way Proxy

Use one Elinta HomeBox Slim or another OCPP 1.6J charger with Circle Link and the Home Assistant OCPP integration.

- **Circle Link** answers charger requests, including authorization and transaction start. A Circle Link outage closes the charger session.
- **Home Assistant** receives a copy of charger calls while connected. The proxy translates transaction IDs for metering, remote stop and charging profiles. If HA disconnects, Circle Link stays online while the proxy retries.
- **Both** can send commands. Only the requesting backend receives the answer. CSMS→charger commands are serialized (one in flight; Circle Link first). Optional `ha_remote_start_id_tag` rewrites HA remote-start tags so Circle Link can authorize them.

## Before starting

Keep Home Assistant OCPP on **9000**. Set `primary_cp_id` to the Circle Link ID, `secondary_cp_id` to the existing HA charge point ID and `secondary_url` to `ws://homeassistant:9000/` or `ws://<HA_IP>:9000/`. Leave passwords empty unless required.

Start the app and check for **Proxy ready**. When the charger is idle, point it to `ws://<HA_IP>:9100/<CHARGER_ID>`. The proxy disables charger-facing WebSocket pings for Elinta compatibility.

**Use a trusted LAN only.** The incoming WebSocket has no password check. A new charger connection replaces the existing session. See the Documentation tab for installation, verification and rollback.
