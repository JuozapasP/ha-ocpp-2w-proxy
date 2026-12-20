#!/command/with-contenv bashio

set -e
umask 077

bashio::log.info "Starting OCPP two-way proxy"
python3 /opt/ocpp-2w-proxy/render_config.py \
    --options /data/options.json \
    --output /tmp/ocpp-2w-proxy.ini
exec python3 /opt/ocpp-2w-proxy/ocpp-2w-proxy.py --config /tmp/ocpp-2w-proxy.ini --state /data/transactions.json
