# CLAUDE.md

Plotly Dash app for exploring water-quality lab data spatially: upload CSV → map its columns to
roles (location ID, lat/lon, analytes, date, plotting groups, etc.) in a modal → run PCA/PaCMAP on
selected analytes/locations → linked map + biplot views. State lives in Redis. Deployed with
Docker Compose behind nginx.

- [docs/agent-context/codebase-map.md](docs/agent-context/codebase-map.md): layout, state model,
  workflows. Read it before non-trivial changes.
- [docs/agent-context/GOTCHAS.md](docs/agent-context/GOTCHAS.md): traps and known gaps. Read it
  before touching callbacks, Redis, caching or tests.
- [docs/agent-context/BUGS.md](docs/agent-context/BUGS.md): open bugs.
- [docs/DEPLOY.md](docs/DEPLOY.md): production deployment.

## Never launch the app

**Agents never run `python app/app.py` or `server.py`, including in the background for a smoke
test.** The user runs the app. A forgotten dev server has no hot reload and keeps serving stale
code on port 8050, which once made a fixed bug look unfixed. Verify with tests, direct callback
calls, or by reading the diff.

If the user asks for a headless smoke test: never bind port 8050 or 8080 (use `port=0` or 8055),
and wrap the server's lifetime in `try...finally` so it is always shut down.

## Commands

```bash
PYTHONPATH=. pytest test/     # repo root must be on PYTHONPATH; no CI, tests are run locally
docker build -t <tag> .       # only ./app is copied into the image
docker compose -f docker-compose.smoke.yml -p wq-smoke up --build   # local run, port 8081
```

`docker-compose.yml` is the production stack (pulls a pushed image), not for local dev.
Dependencies are in `app/pyproject.toml`; the app is deliberately not an installable package.

## Conventions

- **Use `logging`, never `print()`.** `get_logger(__name__)` from `app/src/logging_config.py` at
  module scope. Only entry points (`app/app.py`, `server.py`) call `configure_logging()`.
- All callbacks are in `app/app.py`. Handle errors with `log_and_prevent_update` /
  `log_and_surface_error` (`app/src/error_handling.py`), not a new try/except.
- Reach Redis through `_store()` so tests can swap it. `app/src/session_manager.py` is legacy.
- Parse dcc.Store JSON with `store_utils.load_store`, not a bare `json.loads`.
- Type hints on all signatures. Docstrings (numpy style, at least one line) on functions, matching
  the target file's density.
- Column-mapping roles: edit `data_model.ROLE_REGISTRY` and the checks in
  `data_mapping.build_mapped_dataset`. The mapping UI is generated from the registry.

## Before changing

- **Column mapping/validation**: read the CSV-upload section of the codebase map first (required
  vs optional roles, what blocks vs warns, why lat/lon are renamed).
- **`plotting.py`**: confirm with the user before changing its hardcoded `LATITUDE`, `LONGITUDE`,
  `MAP-MARKER-SIZE`, `PMAP1`, `PMAP2` or `metals` names; the mapping layer is built to satisfy
  them. PCA axes are not hardcoded (`x_col`/`y_col`).
- **Colours**: `make_color_dict` gives `"Unassigned"` a fixed light grey and keeps it out of the
  palette.
- **Clustering**: the `"pca"` feature space deliberately uses unscaled PCA scores, not the min-max
  scaled biplot scores, which would distort variance proportions.
- **Legend wrapping** (`_wrap_legend_label`): never split a location code or a date; an over-long
  line is preferred.
