#!/usr/bin/env bash
# Usage: sudo bash deploy/deploy-tokyo.sh /path/to/extracted-artifact
set -Eeuo pipefail
umask 077
[[ $EUID == 0 ]] || { echo 'root required' >&2; exit 1; }
src="$(cd "$(dirname "$0")" && pwd)"
dist="$(cd "${1:?supply directory containing binary and SHA256SUMS}" && pwd)"
bin=video-hub-linux-amd64
domain=video.cplearn.me
sni=/etc/nginx/stream.d/sni-mux.conf
site=/etc/nginx/sites-available/$domain
link=/etc/nginx/sites-enabled/$domain
unit=/etc/systemd/system/video-hub.service
exe=/usr/local/bin/video-hub
config=/etc/video-hub/hub.env
[[ $(uname -m) == x86_64 && -f $sni && ! -L $sni && ! -L $site ]]
for cmd in python3 nginx certbot systemctl curl openssl sha256sum ss; do command -v "$cmd" >/dev/null; done
(cd "$dist"; grep -Ex '[0-9a-f]{64}  video-hub-linux-amd64' SHA256SUMS | sha256sum -c -)
if [[ -e $link || -L $link ]]; then
    [[ -L $link && $(readlink -f "$link") == "$site" ]] || { echo 'Unexpected nginx site link' >&2; exit 1; }
fi
nginx -t
backup=$(mktemp -d /var/backups/video-hub.XXXXXXXX)
echo "Backup directory $backup"
python3 "$src/sni.py" "$sni" > "$backup/sni.next"
cp -a "$sni" "$backup/sni.before"
[[ ! -f $site ]] || cp -a "$site" "$backup/site"
[[ ! -L $link ]] || touch "$backup/link"
[[ ! -f $exe ]] || cp -a "$exe" "$backup/exe"
[[ ! -f $unit ]] || cp -a "$unit" "$backup/unit"
if ! id video-hub &>/dev/null; then
    useradd --system --user-group --no-create-home --home-dir /var/lib/video-hub --shell /usr/sbin/nologin video-hub
fi
install -d -m 0700 /etc/video-hub
install -d -m 0700 -o video-hub -g video-hub /var/lib/video-hub
if [[ ! -e $config ]]; then
    {
        echo 'LISTEN_ADDR=127.0.0.1:18090'
        echo 'DATA_DIR=/var/lib/video-hub'
        echo 'PUBLIC_BASE_URL=https://video.cplearn.me'
        echo "CLIENT_API_TOKEN=$(openssl rand -hex 32)"
        echo "WORKER_AUTH_TOKEN=$(openssl rand -hex 32)"
        echo 'MAX_STORAGE_BYTES=10737418240'
        echo 'WORKER_OFFLINE_TIMEOUT_SEC=45'
        echo 'MAX_JOB_RETRIES=3'
    } > "$config"
fi
chmod 0600 "$config"
rollback() {
    local code=$?
    trap - ERR
    set +e
    echo "Deployment failed, restoring files from $backup" >&2
    cp -a "$backup/sni.before" "$sni"
    [[ -e $backup/link ]] || rm -f "$link"
    if [[ -e $backup/site ]]; then cp -a "$backup/site" "$site"; else rm -f "$site"; fi
    nginx -t && systemctl reload nginx
    if [[ -e $backup/exe ]]; then
        install -m 0755 "$backup/exe" "$exe.next" && mv -f "$exe.next" "$exe"
    else
        systemctl disable --now video-hub
        rm -f "$exe"
    fi
    if [[ -e $backup/unit ]]; then cp -a "$backup/unit" "$unit"; else rm -f "$unit"; fi
    systemctl daemon-reload
    [[ ! -e $backup/unit ]] || systemctl restart video-hub
    exit "$code"
}

wait_for_sni() {
    local attempt consecutive=0 health
    # Old reuseport workers can still accept :443 after the new backend binds.
    # Keep transient listener and TLS failures inside the conditional (ERR trap).
    for ((attempt = 1; attempt <= 15; attempt++)); do
        if ss -tln | grep -E '[[:space:]]127\.0\.0\.1:10450([[:space:]]|$)' >/dev/null &&
            health=$(curl --resolve "$domain:443:127.0.0.1" --noproxy '*' --max-time 5 -fsS "https://$domain/healthz"); then
            consecutive=$((consecutive + 1))
            if ((consecutive == 2)); then
                printf '%s\n' "$health"
                return 0
            fi
        else
            consecutive=0
            echo "SNI health check pending ($attempt/15)" >&2
        fi
        if ((attempt < 15)); then sleep 1; fi
    done
    echo "SNI health check did not stabilize after 15 attempts" >&2
    return 1
}

trap rollback ERR
install -m 0755 "$dist/$bin" "$exe.next"
mv -f "$exe.next" "$exe"
install -m 0644 "$src/video-hub.service" "$unit"
systemctl daemon-reload
systemctl enable video-hub
systemctl restart video-hub
curl -fsS --retry 8 --retry-connrefused --retry-delay 1 http://127.0.0.1:18090/healthz
vhost="$src/nginx-video.cplearn.me.conf"
if [[ ! -f /etc/letsencrypt/live/$domain/fullchain.pem ]]; then
    install -d -m 0755 /var/www/certbot
    sed '/^# TLS backend/,$d' "$vhost" > "$site"
    [[ -L $link ]] || ln -s "$site" "$link"
    nginx -t
    systemctl reload nginx
    certbot certonly --non-interactive --webroot -w /var/www/certbot --cert-name "$domain" -d "$domain" \
        --deploy-hook "systemctl reload nginx"
fi
install -m 0644 "$vhost" "$site"
[[ -L $link ]] || ln -s "$site" "$link"
install -m 0644 "$backup/sni.next" "$sni"
nginx -t
systemctl reload nginx
wait_for_sni
trap - ERR
echo "Ready. Read keys as root from $config"
