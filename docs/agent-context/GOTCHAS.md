# Gotchas

Traps and known gaps only. How the app works is in [codebase-map.md](codebase-map.md); open bugs
are in [BUGS.md](BUGS.md).

## Callbacks and state

- **Every store write needs a new token** (`StateStore.new_token`), or dependent callbacks (e.g.
  `update_map` on `meta-data`) won't re-fire.
- **Graph `selectedData` goes stale.** Dash keeps it across redraws and selections on other
  graphs. Don't read biplot selections directly; use `plot-selection-store`
  (`track_plot_selection`), and add any new biplot redraw trigger to its Inputs. A trigger that
  redraws only one biplot must keep the other's selection (see the PCA axis case there).
- **The two biplot callbacks share `_BIPLOT_INPUTS`**: a new redraw trigger for both goes there.
- **A new Apply input has several homes**: `ApplyInputs` and `pending_changes` (`pending.py`),
  `_APPLY_INPUTS` and the callbacks that unpack it (`highlight_apply_button`, `request_export`,
  `resolve_export`), the `applied` record in `process_working_data`, and the reduction cache key.
- **A new download** needs a button in `_EXPORT_TARGETS`, its own `export-*-request` store and an
  output in `request_export`/`resolve_export`, or it skips the pending-changes popup.
- **Any `session` write resets unapplied dropdown and date edits**: `update_dropdowns` and
  `update_date_filter_picker` reload the last-applied values (e.g. after a colour override or a
  new custom group).
- **`update_map` must not take `custom-color-overrides` as an Input**: a full rebuild resets
  pan/zoom. `patch_map_colors` recolours in place.

## Redis

- Use the binary client in `StateStore`. `session_manager`'s pool has `decode_responses=True`,
  which corrupts parquet.
- The local `daily_driver` env has redis-py 3.5.3 (no `COPY`), so tests use `FakeRedis` in
  `test/src/test_state_store.py`. Docker installs `redis>=4.0`.

## Tests

- Run with the repo root on `PYTHONPATH`; there is no `app/__init__.py` or `pytest.ini`.
- `app.py` imports `src.*` while tests import `app.src.*`, which gives two module objects. App
  tests use `make_store(store_cls=app.StateStore)` so `except StateMissing` matches.
- Callbacks that read `ctx.triggered_id` need `_fake_callback_context`
  (`test/src/test_app_callbacks.py`).
- Callback coverage is partial, and there are no layout or browser tests.

## Known gaps

- **Reduction caches** (whole result and PaCMAP-only): bump `REDUCTION_CACHE_VERSION` (`state_store.py`) when the PCA/PaCMAP
  pipeline changes, or old results are served for up to 24 h after their last use. Add any new Apply input to
  the key in `process_working_data`.
- **Provenance** (`provenance.py`) reads fit settings from the optional `fit_info` dict. A new
  estimator or transform step must write into it. Every `fit_info` value of an Apply is cached in
  `dr:info`, so changing what is recorded also needs a `REDUCTION_CACHE_VERSION` bump.
- `make_custom_cache_key_dimensionReduction` in `cache_initialize.py` is unused;
  `generate_df_hash_version` in the same file is used.
- **"User ID" is an unauthenticated namespace.** Anyone entering the same ID sees those saved
  sessions. Check with the user before changing ID handling.
- **Column mappings are not saved** (deliberate scope decision).
- **Production deploy is unverified** on a live droplet (see [../DEPLOY.md](../DEPLOY.md)).
- **Upload size**: nginx caps request bodies at 10 MB (`client_max_body_size`), and uploads are
  sent base64-encoded.
