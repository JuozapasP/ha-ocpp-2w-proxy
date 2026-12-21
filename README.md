# Elinta HomeBox · OCPP two-way proxy for Home Assistant

Connect one OCPP 1.6J charger to Circle Link and the [Home Assistant OCPP integration](https://github.com/lbbrhzn/ocpp) at the same time. This Home Assistant OS app runs on **aarch64** and **amd64**.

```text
Elinta HomeBox Slim  ── ws://<HA_IP>:9100/<CHARGER_ID> ──►  Proxy
                                                           ├─► Circle Link (wss, primary)
                                                           └─► Home Assistant OCPP (port 9000)
```

**Circle Link remains the authority for charging.** Only its replies reach the charger. The proxy sends one command at a time to the charger and gives Circle Link priority. Optional `ha_remote_start_id_tag` rewrites Home Assistant remote-start tags so Circle Link can authorize them. The proxy matches their different transaction IDs so Home Assistant can track energy and send remote stop or transaction-specific charging profiles. WebSocket pings to the Elinta are disabled.

**Before testing remote starts**, disable any automation that starts charging on every `ocpp_authorization` event. A remote start can trigger that event again. See the [remote start checklist](ocpp_2w_proxy/DOCS.md#test-remote-starts).

## Install or update

1. In Home Assistant, open **Settings → Apps → App store → ⋮ → Repositories**. On older versions use **Settings → Add-ons → Add-on Store**.
2. Add `https://github.com/JuozapasP/ha-ocpp-2w-proxy`. If already installed, use **Check for updates**.
3. Install or update **OCPP Two-Way Proxy** while the charger is idle. Set `primary_cp_id`, `secondary_cp_id` and `secondary_url`. Keep the OCPP integration on port **9000**.
4. Start the app. Change the charger URL to `ws://<HA_IP>:9100/<CHARGER_ID>`.

Read the [configuration, verification and rollback guide](ocpp_2w_proxy/DOCS.md) before switching. Keep port 9100 on a trusted LAN. If Circle Link is unavailable the charger must reconnect. The app does not switch authorization to Home Assistant.

## Development

The [runtime](ocpp_2w_proxy/ocpp-2w-proxy.py) is maintained here, based on [ocpp-balanz/ocpp-2w-proxy](https://github.com/ocpp-balanz/ocpp-2w-proxy/tree/5e02d2ce3becb4c334c57e21f386906376ff537c) under the [MIT license](ocpp_2w_proxy/UPSTREAM_LICENSE). The image copies the same source the tests run.

Run the suite with Python 3.12 or 3.13 and the OpenSSL command-line tool available.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install websockets==15.0.1 PyYAML
.venv/bin/python -m unittest discover -s tests -v
```

The tests use loopback WebSockets, fake IDs, a temporary CA and simulated backends. They do not contact a charger, Home Assistant or Circle Link.
