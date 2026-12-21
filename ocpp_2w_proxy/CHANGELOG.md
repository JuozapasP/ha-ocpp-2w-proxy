# Changelog

## 1.3.0

- Optional `ha_remote_start_id_tag`: when set, rewrite Home Assistant's random `RemoteStartTransaction` idTag to a Circle Link–known tag, and map that tag back to HA's original idTag on mirrored `Authorize` / `StartTransaction` / `StopTransaction` calls. Primary remote starts and physical RFID swipes are left unchanged. Empty (default) disables the feature.
- Serialize CSMS→charger `CALL` frames to at most one in flight per charger. Primary commands are preferred over Home Assistant when dequeuing. A bounded queue (10) returns `CallError` when full; a 15s per-command timeout returns `CallError` and advances the queue. Charger→CSMS calls and all responses stay unserialized so authorization can proceed during an in-flight command.

## 1.2.0

- Match Home Assistant and Circle Link transaction IDs for meter readings, stops and transaction-specific charging profiles. Restore active pairs after a restart.
- Route command replies and errors to the correct backend even when both choose the same message ID.
- Keep Circle Link responsive while HA is starting, slow or disconnected. Restore missing boot and current connector status on HA reconnect.
- Support an optional HA OCPP authorization key. Keep OCPP payloads out of normal logs.
- Accept chargers that omit the WebSocket subprotocol. Use TCP keepalive without sending WebSocket pings to the Elinta.
- Bundle the tested proxy source in the app and use a multi-architecture Home Assistant base image. Existing 1.1.0 settings remain compatible.

## 1.1.0

- `primary_cp_id`, `secondary_cp_id`, and `secondary_url` default to empty. Startup fails with a log error until each one is set. The repository no longer ships a charge point id or a LAN address.
- `primary_url` still defaults to `wss://ocpp.circlelink.app/`.

## 1.0.0

- First release of the Home Assistant add-on.
- Installs ocpp-2w-proxy at commit `5e02d2ce3becb4c334c57e21f386906376ff537c`.
- Patches that commit so one charger path can use a different charge point id on each CSMS, hyphenated ids are accepted, charger-facing WebSocket pings are disabled, and a down secondary CSMS does not drop Circle Link.
