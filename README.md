# Spatial_WQ

Plotly Dash app for exploring water-quality lab data spatially: upload a CSV, map its columns,
then explore a site map alongside PCA and PaCMAP biplots. Sessions can be saved or downloaded;
the Apply button is highlighted, and downloads ask first, while results are out of date. Requires
Redis.

## Run locally

```bash
docker compose -f docker-compose.smoke.yml -p wq-smoke up --build   # http://localhost:8081
```

## Test

```bash
PYTHONPATH=. pytest test/
```

## Docs

- [Deployment](docs/DEPLOY.md)
- [Codebase map](docs/agent-context/codebase-map.md)
