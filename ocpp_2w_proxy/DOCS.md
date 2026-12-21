# OCPP Two-Way Proxy

This app connects one Elinta HomeBox Slim or another OCPP 1.6J charger to Circle Link and the [Home Assistant OCPP integration](https://github.com/lbbrhzn/ocpp). Circle Link is the primary central system. It decides which charge requests to accept.

## Before switching

- Use Home Assistant OS on amd64 or aarch64. The app runs under Supervisor.
- Verify that the charger works directly with Home Assistant OCPP. Keep the integration listening on port **9000** with OCPP 1.6 enabled. Save the original charger URL and credentials.
- Obtain the charge point ID that Circle Link assigned to the charger. It can differ from the ID used by Home Assistant.
- Wait for the charger to be idle. Changing the server URL disconnects the current OCPP session.
- Restrict access to port **9100** to the charger or its trusted network. The incoming socket uses plain WebSockets without authentication. A new connection can replace the current one and send events under both configured IDs. Never forward this port to the internet.

## Install or upgrade

1. In Home Assistant open **Settings → Apps → App store**. Older releases call this **Settings → Add-ons → Add-on Store**.
2. Select **⋮ → Repositories** and add `https://github.com/JuozapasP/ha-ocpp-2w-proxy`.
3. Choose **Check for updates**. Install **OCPP Two-Way Proxy** or update the existing installation. The local image build needs access to GitHub Container Registry and PyPI.
4. When updating, keep the existing IDs and ports. Restart the app once. Let the Elinta reconnect automatically. Reboot the idle charger only if it fails to reconnect after you verify the app is ready and the network settings are correct.

**Before testing an upgrade**, disable any automation that starts charging on every `ocpp_authorization` event. Both an authorization request and a transaction start can fire that event, even without an RFID swipe. A start triggered by the event can produce another event indefinitely.

For a 15-minute delayed start, trigger once when the connector enters `Preparing`. Use `mode: single`, cancel if the car is unplugged, and check again after 15 minutes that the connector is still preparing with no active transaction. Send one start and notify on failure. Avoid automatic retries.

## Configure

Open the app's **Configuration** tab. Replace all placeholders with your own values. For a typical installation the YAML looks like this.

```yaml
listen_port: 9100
primary_url: "wss://ocpp.circlelink.app/"
primary_cp_id: "<YOUR_CIRCLELINK_ID>"
secondary_url: "ws://homeassistant:9000/"
secondary_cp_id: "<CHARGER_ID>"
ha_remote_start_id_tag: ""
log_level: info
```

| Setting | What to enter |
| --- | --- |
| `primary_cp_id` | Required. The exact Circle Link charge point ID. |
| `secondary_cp_id` | Required. The WebSocket path ID in Home Assistant OCPP, including any hyphens. Use the ID from the working charger URL. |
| `secondary_url` | Required. The HA integration's base URL. Use `ws://homeassistant:9000/` inside the app or `ws://<HA_IP>:9000/` with HA's LAN address. |
| `primary_url` | Defaults to `wss://ocpp.circlelink.app/`. Enter only a base URL, as for the secondary. |
| `primary_auth_password` | Leave empty unless Circle Link requires HTTP Basic authentication. The username is `primary_cp_id`. |
| `secondary_auth_password` | If the HA OCPP integration requires an authorization key, enter it here. The username is `secondary_cp_id`. Leave empty to pass the charger's existing Authorization header to HA, if present. |
| `ha_remote_start_id_tag` | Optional. A Circle Link–known RFID/idTag (max 20 characters). When set, Home Assistant `RemoteStartTransaction` calls replace HA's random idTag with this value on the way to the charger, and map it back for HA on `Authorize` / `StartTransaction` / `StopTransaction`. Leave empty to disable. Do not put personal tags in shared configs or public issues. |
| `listen_port` | Keep at 9100. To use a different LAN port change the **host** port under **Network** and use that port in the charger URL. |
| `log_level` | `info` shows connection events and charge point IDs. `debug` also shows payloads, including meter values and RFID tags. Use `warning` or `error` for quieter logs. |

Keep both IDs out of the base URLs. The app appends them. Never put passwords in URLs. Use `wss://` when the backend supports it, especially with passwords. Basic authentication over `ws://` is unencrypted. The app checks server certificates using the system trust store.

Save, start the app and enable **Start on boot**. If the log says a setting is empty, fill it in and restart. Wait for **Proxy ready** and **Charger-facing WebSocket pings disabled**. The app opens the two backend connections only after the charger connects.

## Connect the Elinta and verify

1. Set the charger OCPP URL to `ws://<HA_IP>:9100/<CHARGER_ID>`. Use HA's LAN IP, not the internal name `homeassistant`. If the charger appends its own ID, enter the base URL only. Keep the same charger ID across reconnects.
2. Check the app log for **Connected to primary** and **Connected to secondary**. Confirm Circle Link shows the correct charger online and Home Assistant shows the original device. If HA prompts for OCPP discovery, complete it and allow a few seconds for the retry.
3. Verify that the device stays online for several minutes. During the next supervised charging session, check that power and session energy update in HA and the session ends on both systems. A remote stop from HA should target the active transaction.
4. Keep charging schedules and limits consistent. Both backends can send commands and configuration changes to the charger.

### Test remote starts

1. Start one supervised session from Circle Link first. Confirm the car is drawing power and both systems show a single transaction. Stop it and verify both systems return to idle.
2. For HA starts, enter a tag authorized by Circle Link for this purpose in `ha_remote_start_id_tag` and restart the app while idle. Keep it empty to pass HA's original tag through unchanged. Circle Link may reject an unregistered tag.
3. Prefer a dedicated virtual tag. OCPP 1.6 `Authorize` identifies the tag but omits the connector and remote command ID. If someone swipes the very same tag during a pending HA start, the proxy cannot distinguish the two in HA. Circle Link always receives the original charger message.
4. After the cooldown, request one start from HA. Verify the car draws power and the session appears once in Circle Link. An accepted remote command alone doesn't prove authorization or energy transfer.

If troubleshooting requires a trace, set `log_level` to `debug` for one supervised start, then restore `info`. The trace can contain private RFID and account identifiers. Keep it local. An app-generated tag can be temporary or restricted to Circle Link. Confirm that Circle Link allows reuse before configuring any tag.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No charger connection | Confirm the charger uses HA's LAN address, the published host port and a nonempty ID. Use OCPP 1.6J. |
| Primary connection fails | Check internet access, the Circle Link ID, TLS and credentials. A primary outage closes the charger socket. The listener remains ready for the charger's next connection. |
| Secondary unavailable | Ensure HA OCPP is listening on 9000. Try `ws://homeassistant:9000/` if the app cannot reach HA by its LAN address. Check the HA authorization key on HTTP 401. Never point either backend at the proxy's own port. |
| Session values missing | Verify that both systems accept the tag used to charge. A rejected or missed transaction start can prevent ID matching. Inspect each backend's logs. Redact charge point IDs and tags before sharing logs. |

## How traffic and recovery work

- The charger sees only Circle Link's replies and errors. HA's answers to charger calls are consumed by the proxy. The proxy gives backend commands unique IDs on the charger socket and restores each original ID on the way back.
- One backend command can be outstanding on the charger. Up to 10 others can wait. Circle Link goes first and can displace the newest waiting HA command if the queue fills. The backend receives a `CALLERROR` on overflow, expiry or a 15-second response timeout. Queued starts expire after 15 seconds and other queued commands after 30 seconds. Charger calls and replies bypass this command queue.
- If HA disconnects, its waiting commands are discarded. A command already sent to the charger keeps its slot until a reply or timeout. Its reply cannot go to a new HA session.
- The proxy rejects duplicate HA starts while a start is pending or charging is active. It also rejects HA starts for 30 seconds after forwarding an HA start or after the charger accepts a Circle Link start. This limits feedback loops even if the configured tag is empty. Circle Link can still issue commands.
- The optional tag applies only when an HA start is sent to the charger. The proxy maps back a matching authorization and transaction start in HA's copy. An unused mapping expires after five minutes. Once Circle Link accepts the transaction, only the matching stop uses the saved HA tag. Tag mappings stay in memory and clear on disconnect.
- On `StartTransaction` the two central systems may assign different transaction IDs. The proxy translates `MeterValues` and `StopTransaction` for HA and translates HA's `RemoteStopTransaction` and transaction-specific `SetChargingProfile` for the charger. Circle Link sees the charger's original calls.
- Active ID pairs are saved in `/data/transactions.json` for recovery across app restarts. The file contains connector numbers, numeric transaction IDs and a fingerprint of the charger and backend configuration. It excludes passwords, RFID tags and message bodies. Changing the incoming ID, backend URLs or backend IDs prevents reuse of the saved pairs.
- A slow or offline HA connection does not block Circle Link. The proxy retries every five seconds. Within the same charger session it resends a missed boot notification and the most recent status per connector. It does not backfill a history of transactions or meter readings. Events during an outage can be lost.
- Elinta HomeBox chargers can ignore WebSocket PINGs. The app sends none to the charger and uses TCP keepalive to detect a lost network connection. Backend WebSocket pings run every 20 seconds. Compression is disabled.
- Use OCPP 1.6J. A charger omitting the WebSocket subprotocol is treated as 1.6. An explicit offer of only 2.x is rejected.

## Rollback

With the charger idle, restore its original OCPP URL, typically `ws://<HA_IP>:9000/<CHARGER_ID>`, and any original charger credentials. Verify the direct connection to Home Assistant, then stop the app to close port 9100. The app does not change the OCPP integration's configuration.

[Source and issues](https://github.com/JuozapasP/ha-ocpp-2w-proxy) · [Upstream proxy](https://github.com/ocpp-balanz/ocpp-2w-proxy) · MIT
