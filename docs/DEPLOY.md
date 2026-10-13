# Deploying to a DigitalOcean droplet

Single always-on droplet (≥2 GB RAM) running the compose stack: nginx (TLS + basic
auth) → gunicorn/Dash app → Redis. The app image is pulled from Docker Hub; nothing is
built on the droplet.

## 1. Build + push the image (from the dev machine)

```bash
docker build -t sjwright90/dash-spatial-app:<version> -t sjwright90/dash-spatial-app:latest .
docker push sjwright90/dash-spatial-app:<version>
docker push sjwright90/dash-spatial-app:latest
```

The image runs standalone (no Redis/nginx needed): 
`docker run --rm -p 8080:8080 sjwright90/dash-spatial-app:latest`. Save/Load Session
shows an error message without a Redis, everything else works.

## 2. First-time droplet setup

Prereqs (done outside this repo): droplet + Docker/Compose, firewall (80/443/SSH),
DNS A record → droplet IP.

```bash
git clone <repo> && cd <repo>
cp .env.example .env            # set SERVER_NAME, APP_TAG, CERTBOT_EMAIL
sudo apt-get install -y apache2-utils
htpasswd -cB .htpasswd <username>   # must exist BEFORE `compose up` (else Docker
                                    # creates a directory at that path)
bash scripts/init-letsencrypt.sh    # seeds temp cert, starts stack, issues real cert
```

Set `CERTBOT_STAGING=1` first if you want to dry-run issuance without LE rate limits
(then delete `certbot/` and re-run with `0`).

Optional on a 2 GB droplet: add 1–2 GB swap (PaCMAP/numba spikes).

## 3. Updating to a new version

```bash
# edit APP_TAG in .env (or leave `latest`)
docker compose pull app && docker compose up -d app
```

## 4. Data

- Redis stores saved sessions as hash `session:{session_id}` → field → JSON string.
  **No TTL**; entries persist until `delete_session` is called. AOF persistence in the
  `redis-data` named volume survives container/droplet restarts.
- Port to a new version: `redis-cli --scan --pattern 'session:*'` / `HGETALL`, or copy
  the volume. Keep the key layout stable across versions.
- Redis is not published on a host port; reachable only on the compose network.

## Notes

- `nginx/templates/app.conf.template` is rendered by the nginx image's envsubst at
  start (only `${SERVER_NAME}` is substituted).
- Cert state lives in `./certbot` (git-ignored) — back it up or accept re-issuing.
- Gunicorn: 2 workers, 120 s timeout (matches nginx proxy timeouts).
