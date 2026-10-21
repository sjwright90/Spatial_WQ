#!/usr/bin/env bash
# One-time TLS bootstrap for the compose stack. Run on the droplet from the repo root
# AFTER: DNS A record points at this droplet, .env has SERVER_NAME (+ optional
# CERTBOT_EMAIL), and ./.htpasswd exists.
#
# Why: nginx's 443 block references certs that don't exist on first boot, so it would
# crash-loop before certbot can issue. We seed a throwaway self-signed cert, start
# nginx, get the real cert via the webroot challenge, then reload.
set -euo pipefail

cd "$(dirname "$0")/.."
set -a; source .env; set +a
: "${SERVER_NAME:?set SERVER_NAME in .env}"

DATA=./certbot/conf
LIVE="$DATA/live/$SERVER_NAME"
EMAIL_ARG="--register-unsafely-without-email"
[ -n "${CERTBOT_EMAIL:-}" ] && EMAIL_ARG="--email $CERTBOT_EMAIL"
STAGING_ARG=""
[ "${CERTBOT_STAGING:-0}" = "1" ] && STAGING_ARG="--staging"

[ -f ./.htpasswd ] || { echo "Missing ./.htpasswd (see docs/DEPLOY.md)"; exit 1; }

mkdir -p "$DATA" ./certbot/www

# Generated locally rather than downloaded - no dependence on upstream file paths.
if [ ! -f "$DATA/options-ssl-nginx.conf" ]; then
  echo "### Writing options-ssl-nginx.conf"
  cat > "$DATA/options-ssl-nginx.conf" <<'EOF'
ssl_session_cache shared:le_nginx_SSL:10m;
ssl_session_timeout 1440m;
ssl_session_tickets off;
ssl_protocols TLSv1.2 TLSv1.3;
ssl_prefer_server_ciphers off;
ssl_ciphers "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384";
EOF
fi
if [ ! -f "$DATA/ssl-dhparams.pem" ]; then
  echo "### Generating DH params (takes a minute)"
  openssl dhparam -out "$DATA/ssl-dhparams.pem" 2048
fi

if [ -f "$LIVE/fullchain.pem" ] && [ -f "$DATA/renewal/$SERVER_NAME.conf" ]; then
  echo "Real cert already present for $SERVER_NAME; nothing to do."
  exit 0
fi

echo "### Creating temporary self-signed cert for $SERVER_NAME"
mkdir -p "$LIVE"
openssl req -x509 -nodes -newkey rsa:2048 -days 1 \
  -keyout "$LIVE/privkey.pem" -out "$LIVE/fullchain.pem" -subj "/CN=localhost"

echo "### Starting app + nginx"
docker compose up -d app redis nginx

echo "### Replacing temporary cert with a real one"
mv "$LIVE" "$LIVE.placeholder"
rm -rf "$DATA/archive/$SERVER_NAME" "$DATA/renewal/$SERVER_NAME.conf"
if ! docker compose run --rm --entrypoint certbot certbot certonly --webroot \
    -w /var/www/certbot $STAGING_ARG $EMAIL_ARG -d "$SERVER_NAME" \
    --rsa-key-size 4096 --agree-tos --non-interactive; then
  echo "### certbot failed - restoring placeholder cert so nginx stays up"
  rm -rf "$LIVE" "$DATA/archive/$SERVER_NAME" "$DATA/renewal/$SERVER_NAME.conf"
  mv "$LIVE.placeholder" "$LIVE"
  exit 1
fi
rm -rf "$LIVE.placeholder"

echo "### Reloading nginx"
docker compose exec nginx nginx -s reload
docker compose up -d certbot
echo "Done: https://$SERVER_NAME"
