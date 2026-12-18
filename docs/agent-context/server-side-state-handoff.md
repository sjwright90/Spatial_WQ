# HANDOFF: Server-side state migration (dcc.Store JSON -> Redis)

> **Note to the next agent — read first.** This plan came from a quick review, not a
> deep audit. **Before implementing anything, independently re-verify the logic and the
> complexity estimate**: re-read every callback that touches `session`/`working-data`/
> `meta-data` in `app/app.py` (line refs below may be stale), confirm the trigger
> semantics of `Input("session","data")` fan-out survive the token approach, confirm the
> "~1-2 days / mostly mechanical" lift is realistic (check `DataPlotter`, `SessionManager`,
> `pandas_to_json`/`json_to_pandas` date handling, and custom-group/clustering paths),
> and challenge the partitioning below. Report any disagreement to the user before coding.
> Open items needing user approval first: new dependency (`pyarrow`) vs pickle, session-state
> schema change, snapshot/save-load format change, branch name `feature/server-side-state`.
> Ask which Python/conda env to use before running pytest. Never launch the app.

# Server-side state migration — review (lift & feasibility)

## Context
All cross-callback state round-trips through `dcc.Store` as JSON strings. `df_master`
(whole dataset) lives inside `session`; `working-data` holds the PCA/PaCMAP frames. Every
callback that touches data does `load_store` + `json_to_pandas` (full parse) and the blob
is shipped browser<->server on every State/Input. Redis (redis-py, `session_manager.py`)
and a Redis container already exist but are only used for the manual save/load UI.
Gunicorn runs 4 workers (Dockerfile:30) -> any in-process cache is wrong; Redis is the right fit.

**Verdict: feasible, medium lift (~1-2 days), mostly mechanical. Redis preferred; no Flask-Caching needed.**

## Where the blobs are today (app/app.py)
- `session` (df_master JSON + meta_data + plotting_data + custom groups): read by ~12 callbacks
  (slider 419, date picker 466/523, dropdowns 572, color overrides 679/716, process_working_data 890,
  custom-group 1063-1367, downloads 1380-1440). Written by confirm_mapping 189, load_session_data 305,
  apply/reset overrides, process_working_data, finalize_custom_group.
- `working-data` (df_plot_pca/df_plot_pmap JSON): written 890, read by plot_data 1443 (every plot
  interaction re-parses it via `DataPlotter.initialize_data`, data_manager.py:210-242) and 979.
- `meta-data`: small-ish, read by map/plot/color callbacks. `raw-upload-store`: full CSV text staged between upload steps.
- `custom-color-overrides`, `custom-group-draft`, `map-relayout-store`, `side_click`, `date-filter-bounds-store`: tiny UI state.

## Proposed partitioning (by lifetime / who needs it, not just size)
Server-side (Redis), all keyed `wq:{sid}:*` with TTL, **distinct prefix from the existing `session:{user_id}` snapshots**:
| Key | Contents | Written by | Notes |
|---|---|---|---|
| `raw` | uploaded CSV text | stage_raw_upload | short TTL (~15 min), deleted on confirm |
| `df` | `df_master` | confirm_mapping, finalize_custom_group | versioned; replaces json blob |
| `meta` | meta_data (cols, colors, plotting_data, custom groups) | confirm_mapping, overrides, custom group | JSON is fine (small) |
| `dr:{hash}` | df_plot_pca, df_plot_pmap | process_working_data | key = hash(df version + features + locs + neighbors + date range) -> fixes the "PCA reruns every Apply" GOTCHA for free |

Client-side (stay `dcc.Store`, memory):
- `session` shrinks to a tiny token `{sid, df_ver, meta_ver}` — **kept as the Input trigger** so every
  callback that fires off `Input("session","data")` keeps identical trigger semantics. `working-data`
  likewise becomes `{dr_key}`. `meta-data` becomes a version token (callbacks load meta from Redis).
- Overrides / group draft / relayout / side_click / date bounds: unchanged (tiny, UI-only; overrides persisted into server `meta` on apply).
- `sid` = `uuid4` generated per page load (layout function in home.py), so no cookie/SECRET_KEY needed.

## Implementation steps
1. New `app/src/state_store.py`: `StateStore` with `put_df/get_df`, `put_json/get_json`, `touch(ttl)`, `new_token()`; separate **binary** Redis client (current pool uses `decode_responses=True`, which breaks bytes). Reuse host/port env from `session_manager.py`.
2. Serialization: DataFrames as parquet (needs `pyarrow` — new dependency, **needs your OK**) or pickle (no new dep, fine for trusted internal Redis). Recommend parquet; preserve the date-column handling now in `pandas_to_json`/`json_to_pandas` (`data_process.py`).
3. Adapt `DataPlotter` (data_manager.py:190-350) and `SessionManager.add_custom_group/package_plotting_data` (353-482) to take DataFrames rather than JSON strings; `DataPreprocessor.get_session_dict` keeps shape but `df_master` goes to the store.
4. Rewrite callbacks mechanically: replace `load_store(session)` + `json_to_pandas(...)` with `store.get_df(sid)` / `store.get_meta(sid)`; State/Input keep the same ids. Add `sid` to `State` lists. Wrap with existing `log_and_*` decorators.
5. Missing/expired key -> surface alert "session expired, re-upload" (new failure mode).
6. Manual save/load/download: save = snapshot of the sid's keys under existing `session:{user_id}` hash (format change; old saved blobs need a loader shim or are dropped — your call).
7. Retire `raw-upload-store` payload (store only `{columns}` client-side).
8. Tests: new `test/src/test_state_store.py` (mock Redis like test_session_manager.py); update callback smoke test. No assertion edits to existing tests.

## Feasibility risks / decisions
- **Redis becomes mandatory** for the app to function (today the image runs standalone). Mitigation: dev-only in-process fallback behind env flag, documented as single-worker only.
- Redis memory: size `maxmemory` + `allkeys-lru`/TTL; compose currently uses AOF, so large parquet blobs get persisted — consider a no-AOF ephemeral DB index for `wq:*`.
- Upload still sends the CSV base64 once (dcc.Upload limitation) — unavoidable, but it's one hop instead of every callback.
- Multi-tab: uuid-per-page-load means a reload orphans old state until TTL (acceptable).
- `session_id` unauthenticated shared-namespace gotcha is unchanged/out of scope.
- Per CLAUDE.md: touches session-state schema + adds a dependency -> confirm before implementing; work on branch `feature/server-side-state` (currently on `main`). Will ask which Python/conda env before running pytest. Won't launch the app.

## Verification
- `PYTHONPATH=. pytest test/` (new store tests + existing suite).
- Direct invocation of rewritten callbacks against a fake/mock Redis: upload->confirm->apply->plot round trip, custom-group finalize, expiry path.
- Payload check: assert `session`/`working-data` store payloads are < ~1 KB.
- Manual browser pass by user (docker-compose with Redis), compare plots to pre-migration.
