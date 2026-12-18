# Codebase map

How the app fits together and how data moves through it. Conventions and test commands are in
`CLAUDE.md`, fragile areas in [GOTCHAS.md](GOTCHAS.md), deployment in [../DEPLOY.md](../DEPLOY.md).

## Orientation

A single-page Plotly Dash app for exploring water-quality lab data spatially. The user uploads a
CSV, maps its columns to roles, and gets a site map plus PCA and PaCMAP biplots. Working state
lives in Redis, which is required. Sessions can be saved there (1 week) or downloaded as a `.zip`.

## Entry points

| Path | Server | Port | Notes |
|---|---|---|---|
| `Dockerfile` | gunicorn `app:server`, 4 workers, 360 s timeout | 8080 | Only `./app` is copied into the image |
| `docker-compose.yml` | the above + Redis, nginx, certbot | 80/443 | Production; pulls a pushed image |
| `docker-compose.smoke.yml` | builds this checkout + Redis | 8081 | Local smoke test |
| `python app/app.py` | Dash dev server | 8050 | User only; agents don't launch the app |
| `server.py` | Waitress + opens a browser | 8080 | Desktop use; not in the image |

## Layout

```
app/
  app.py                  Flask + Dash objects and every @app.callback
  pages/home.py           layout, dcc.Stores, column-mapping modal; create_page_map()
  pages/www/style/        inline style dicts
  src/
    data_model.py         ColumnRole, ROLE_REGISTRY, ColumnMapping
    data_mapping.py       build_mapped_dataset(): validate and coerce an upload
    data_manager.py       DataPreprocessor, DataPlotter, SessionManager
    data_process.py       subsetting, colour dicts, coordinates, export frames, legacy JSON
    state_store.py        StateStore: all Redis state, snapshots, zip bundles
    provenance.py         history events for the zip's provenance.json
    pending.py            screen inputs vs. the ones results were calculated from
    compositional_data_functions.py   CLR transform and scaling
    dimension_reduction_functions.py  PCA (up to 5 components) and PaCMAP
    clustering_functions.py           KMeans for auto-generated custom groups
    plotting.py           make_map, make_fig_pca, make_fig_pmap, empty_fig
    callbacks.py          callback_prevent_initial_output decorator
    error_handling.py     log_and_prevent_update, log_and_surface_error
    logging_config.py     get_logger, configure_logging
    store_utils.py        load_store, dump_store
    cache_initialize.py   df hash (used); cache-key builder (unused)
    session_manager.py    legacy Redis hash helpers (unused by callbacks)
nginx/, scripts/          production proxy template and Let's Encrypt bootstrap
test/src/                 one test file per module; test_app_state_callbacks.py runs
                          callbacks end to end against a fake Redis
```

## State

| Where | What |
|---|---|
| `dcc.Store` `sid` | uuid per page load (`app.layout` is a callable) |
| `session`, `meta-data`, `working-data` | `{sid, ver}` tokens only; a new `ver` re-fires dependents |
| Redis db 1, `wq:{sid}:*` | `raw` (15 min), `df` (parquet), `meta` (session doc), `dr:pca/pmap/ldg/info`, `provenance`, `clustering`, `applied`; 24 h sliding TTL |
| Redis db 1, `wq:cache:{hash}:dr:*` | PCA/PaCMAP results shared across tabs and users; 24 h sliding TTL |
| Redis db 1, `wq:pmapcache:{hash}` | PaCMAP coordinates keyed on the numeric input; same sharing and TTL |
| Redis db 0, `session:{user}:{name}:df\|meta\|provenance` | saved snapshots, 1 week |
| Browser only | `raw-upload-store`, `custom-color-overrides`, `custom-group-draft`, `plot-selection-store`, `map-relayout-store`, `side_click`, `date-filter-bounds-store`, `export-pending-target`, `export-*-request` |

The session doc holds `meta_data` (column keys, colour and marker dicts, coordinates),
`plotting_data` (dropdown values and last-applied inputs) and `custom_color_overrides`. A missing
Redis key raises `StateMissing`, shown to the user as "session expired".

## Workflows

### 1. CSV upload -> column mapping -> validation -> session bootstrap

1. **Stage** (`stage_raw_upload`): reads the header, stages the CSV in Redis as `raw`, opens the
   mapping modal. The modal's dropdowns are generated from `ROLE_REGISTRY` with pattern-matching
   ids; `update_group_color_dropdowns` adds an optional colour-column picker per plotting group.
2. **Confirm** (`confirm_mapping`): builds a `ColumnMapping` and runs `DataPreprocessor`, which
   calls `build_mapped_dataset`.
3. Errors keep the modal open with per-field `ValidationIssue`s. On success `df` and the session
   doc are written, old PCA/PaCMAP results and colour overrides are cleared, and new tokens are
   emitted. Warnings also keep the modal open so they can be read.

Design decisions:
- **Required** (blocks upload): location ID, latitude, longitude, at least one numeric analyte
  (simple or CLR), at least one plotting group.
- **Optional** (warns and degrades): date, marker symbol (`"circle"`), map marker size
  (constant), group colours (auto palette).
- CLR columns with zeros or negatives are blocked at upload.
- The mapped lat/lon columns are renamed to `LATITUDE`/`LONGITUDE` because `make_map` reads those
  names, so `plotting.py` doesn't need to know about the mapping.
- The mapping is not saved; every upload is mapped again.

### 2. Apply -> PCA/PaCMAP -> biplots

1. `process_working_data` reads the Apply-time inputs (analytes, locations, neighbours, date
   filter) and calls `process_dimension_reduction`: subset by date, location and analyte, CLR
   transform and scale, then PCA and PaCMAP (seed 42).
2. Results go to `wq:{sid}:dr:*` and the inputs to `plotting_data`. They are also cached under a
   hash of the stored dataset, inputs and library versions (`reduction_cache_key`), so a repeat
   Apply skips the computation. On a miss, `run_pmap` still reuses earlier PaCMAP coordinates if
   the scaled matrix, analytes and neighbours are unchanged (`wq:pmapcache:{hash}`), e.g. after a
   new custom group.
3. `plot_pca_biplot` and `plot_pmap_biplot` rebuild the biplots through `DataPlotter` when working
   data, map selection, group dropdowns, year slider or colour overrides change. PCA axis changes
   rebuild PCA only.

**Pending changes**: Apply records its inputs and the dataset hash in `wq:{sid}:applied`, which a
new upload or session load deletes. `highlight_apply_button` colours Apply when there is no record
or the screen (or dataset, after a custom group) differs from it. `plotting_data` can't be used for
this: it holds upload defaults before the first Apply.

The **date filter** (pickers) limits which rows are computed, on Apply. The **year slider** only
limits which computed points are shown.

### 3. Map

- `update_map` builds the scatter map on Esri World Imagery tiles. `patch_map_colors` recolours it
  in place so pan and zoom survive.
- A map lasso filters the biplots. "Grab map select for PCA/PacMAP" also copies it into the
  location dropdown, so it applies to the next computation.

### 4. Custom groups

The panel collects categories in `custom-group-draft`, filled one of three ways:

- manual choice of sample IDs
- "Create group from selection": the latest PCA or PaCMAP lasso only, tracked by
  `track_plot_selection` (redrawing the selected biplot clears it; map selections are ignored)
- "Run Clustering": KMeans on CLR values or PCA scores of the last-applied inputs; replaces the
  draft

`finalize_custom_group` adds the column to `df` and the group to the plotting dropdowns.

### 5. Save, load, export

- **Save/load** copies `df`, `meta` and `provenance` between db 1 and db 0. PCA/PaCMAP results are not saved, so
  click Apply after loading.
- **Zip** download/upload carries `df.parquet` + `meta.json` + `provenance.json`.
- **Provenance** (`provenance.py`): an append-only history of `upload`, `apply` and `custom_group`
  events with environment, dataset hash and fit settings. Documentation only; never replayed. A new
  upload resets it, and older zips or snapshots load without it.
- **CSV exports**: colour mapping, and custom group assignments.
- **Download guard**: the three download buttons go through `request_export`, and each download
  callback fires off its `export-*-request` store. While results are out of date a popup comes
  first (`resolve_export`: drop input changes, Apply, or download as is). Never-calculated
  sessions aren't guarded, nor is "Store session".

## External services

- **Redis**: required; binary client in `state_store.py` (`REDIS_HOST`, `REDIS_PORT`).
- **Esri World Imagery**: basemap tiles fetched by the browser; no API key.
- **nginx + certbot**: TLS and basic auth in production only.

## Open questions

- There is no user identity: "user ID" is free text, so anyone entering it sees those sessions.
- Should column mappings be reusable across uploads?
