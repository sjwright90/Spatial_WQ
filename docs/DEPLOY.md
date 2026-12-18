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

The app **requires Redis** (all session state is server-side; set `REDIS_HOST`/`REDIS_PORT`).
nginx is optional. For a local smoke test run
`docker compose -f docker-compose.smoke.yml -p wq-smoke up --build` (http://localhost:8081).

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

Before pushing over `latest`, give the image the droplet is running its own tag, so you can roll
back. Then, on the droplet:

```bash
git pull                                      # compose and nginx config change too
# edit APP_TAG in .env (or leave `latest`)
docker compose pull && docker compose up -d   # whole stack, not only `app`
```

Resizing the droplet: it must be powered off. Resize CPU and RAM only if you may want to size
back down; a disk resize can't be undone.

## 4. Data

- Working state: `wq:{sid}:raw|df|meta|dr:*|provenance|clustering|applied` in Redis **db 1**
  (24h sliding TTL, 15 min for `raw`; parquet/JSON), plus the shared PCA/PaCMAP caches
  `wq:cache:*` and `wq:pmapcache:*`.
- Saved sessions: `session:{user}:{name}:df|meta|provenance` in **db 0**, **1-week TTL**. Old
  `session:{user}` hash saves from earlier versions are not readable.
- Redis runs with AOF (`redis-data` volume), `--maxmemory 1gb` and `volatile-lru`
  (only keys with a TTL are evicted). AOF is instance-wide, so `wq:*` is logged too.
  Size `maxmemory` to the droplet; evicted/expired state shows "session expired".
- For durable archives use the app's "Download session (.zip)" (df.parquet + meta.json +
  provenance.json).
- Redis is not published on a host port; reachable only on the compose network.

## Notes

- `nginx/templates/app.conf.template` is rendered by the nginx image's envsubst at
  start (only `${SERVER_NAME}` is substituted).
- Cert state lives in `./certbot` (git-ignored) — back it up or accept re-issuing.
- Gunicorn: 4 workers, 360 s timeout (nginx proxy timeouts are 370 s).
