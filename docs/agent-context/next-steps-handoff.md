# Handoff: after the server-side state migration

Supersedes `server-side-state-handoff.md` (that plan is done: Phase 1 shipped, smoke-tested clean in docker-compose by the user).

## Current state
- State lives in Redis via `app/src/state_store.py` (`StateStore`); stores hold `{sid, ver}` tokens only. Read CLAUDE.md "State model" first.
- Saved sessions: Redis `COPY` to `session:{user}:{name}:df|meta` (db 0, 1 week). Download/upload is a `.zip` (`df.parquet` + `meta.json`). Colour overrides are restored on load/zip and reset on new upload.
- Tests: `conda run -n daily_driver` via PowerShell, `$env:PYTHONPATH="."`, `pytest test/` (177 pass). The env has redis 3.5.3 (no `COPY`), so tests use `FakeRedis` in `test/src/test_state_store.py`; Docker installs `redis>=4.0`.
- Smoke test: `docker compose -f docker-compose.smoke.yml -p wq-smoke up --build` (port 8081). Never launch the app yourself (CLAUDE.md).
- Uncommitted on purpose: the `nginx:1.30.7-alpine` bump in `docker-compose.yml` (pre-existing, not part of this work).

## Candidate next steps (none started; confirm with the user before starting)
1. **Phase 2: PCA/PaCMAP result cache.** Key `dr:{hash}` by hash of df version + features + locations + neighbors + date range + seeds. `StateStore.put_working/get_working` are the place to hook in. Cache is optional/derived, so eviction is safe.
2. **Provenance logging.** Library versions, df hash, per-Apply params, exported inside the bundle (user said storing env params is wanted; reproducibility is only guaranteed within the same Docker image).
3. **Production Redis tuning.** `maxmemory 1gb` is a placeholder; size it from real df/parquet sizes. AOF is instance-wide so `wq:*` is AOF-logged; a separate no-AOF Redis service is the alternative.
4. **BUG-001** in `BUGS.md` (custom group from selection unions stale `selectedData`). Not reproduced; fix likely in `populate_custom_group_from_selection`.
5. **Cleanup of legacy JSON shims** (`pandas_to_json`/`json_to_pandas`, `SessionManager.add_custom_group`/`package_plotting_data`, JSON-string `DataPlotter` paths, unused `session_manager` Redis imports in `app.py`). Existing tests still exercise them, so tests must be updated deliberately (ask before changing assertions).
6. **Durable storage / multi-user (design only so far).** User goals: (a) cheap persistence for a scale-to-zero deployment, (b) multiple users per project and one user across projects, (c) low implementation risk. Agreed direction: no RDBMS yet. `StateStore.save_snapshot/load_snapshot/list_snapshots` is the seam; a backend (parquet in object storage, or Postgres, preferred over SQLite for multi-worker) can replace them. Prerequisite is real user identity/ownership, which does not exist today (`user_id` is a free-text field, `:` disallowed).

## Gotchas learned
- `app.py` imports `src.*`, tests import `app.src.*`: two distinct module objects. App tests build the store with `make_store(store_cls=app.StateStore)` so `except StateMissing` matches.
- Every store write must mint a new token (`StateStore.new_token`) or dependent callbacks (e.g. `update_map` on `meta-data`) won't re-fire.
- Use the binary Redis client in `StateStore`; `session_manager`'s pool is `decode_responses=True` and corrupts parquet.
