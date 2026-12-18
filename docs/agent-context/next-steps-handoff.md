# Candidate next steps

None started; confirm with the user before starting one. Current architecture is in
[codebase-map.md](codebase-map.md), traps in [GOTCHAS.md](GOTCHAS.md).

1. **Speed improvements.** Suggested next; investigated, nothing implemented. Proposed to the user
   as three changes on `feature/speed-improvements`; they haven't yet said which to do.
   a) **Cache PaCMAP on its numeric input** (user's idea). `reduction_cache_key` hashes all of
   `df.parquet`, so a new custom group (or a re-upload with other group/colour columns) reruns
   PaCMAP although no analyte changed. Key a second cache on the scaled matrix from
   `clr_transform_scale`, analyte names, `n_neighbors` and library versions; store coordinates and
   the `pacmap` part of `fit_info`, then join metadata back with `make_df_for_biplot`. Colour
   changes already don't recompute. PCA is too cheap to cache.
   b) **Faster biplots.** `make_base_scatter_plot` spends much of its time in Plotly validation.
   Plain-dict traces were about 2x faster in a prototype (output not compared, and the existing
   tests expect a `Figure`). One `add_traces` call instead of many made no difference.
   c) **Redraw only what changed.** `plot_data` rebuilds both biplots on every trigger, e.g. a PCA
   axis change also rebuilds PaCMAP.

   Local timings (synthetic, 20 analytes; PaCMAP 0.8.0 without `faiss`, so the image will differ;
   browser rendering not timed):

   | Rows / locations | PaCMAP | PCA | One biplot |
   |---|---|---|---|
   | 1,000 / 50 | 0.9 s | 0.03 s | 1.1 s |
   | 5,000 / 100 | 2.2 s | 0.01 s | 2.4 s |
   | 20,000 / 300 | 21 s | 0.02 s | 7.5 s |

2. **Production Redis tuning.** `maxmemory 1gb` is a placeholder; size it from real parquet sizes and
   the uncapped provenance history (mostly sample IDs; one group on 7,700 samples was ~150 KB).
   AOF is instance-wide, so `wq:*` is logged; a separate no-AOF Redis service is the alternative.
3. **Remove legacy JSON shims** (`pandas_to_json`/`json_to_pandas`,
   `SessionManager.add_custom_group`/`package_plotting_data`, JSON-string `DataPlotter` paths,
   `session_manager` imports in `app.py`). Tests still use them, so ask before changing assertions.
4. **Durable storage / multi-user (design only).** Goals: cheap persistence for a scale-to-zero
   deployment, several users per project and one user across projects, low implementation risk.
   Agreed direction: no RDBMS yet. Replace the backend behind
   `StateStore.save_snapshot/load_snapshot/list_snapshots` (parquet in object storage, or Postgres,
   preferred over SQLite for multiple workers). Needs real user identity first.

## Where things stand

- **Pending-change cues are merged** (`app/src/pending.py`, see the codebase map). The user's
  smoke test passed. "Store session" is deliberately not guarded. Applying a colour override or
  creating a custom group still resets unapplied dropdown edits (older behaviour).
- **Provenance logging is merged** (`app/src/provenance.py`, see the codebase map). The user's
  smoke test passed. The follow-up (faiss version, compact `provenance.json`) is covered by tests
  but not yet seen in the running app; history recorded before it keeps the old event layout.
- The user's requirements for it: every run recorded, documents how results were made (no replay),
  custom group methods included, environment identified by versions, no external standard.
- **Not recorded:** the uploaded file's name, and the app's code version (a Docker build tag was
  offered and declined). The upload hash is of the parsed table, not the file.
- A near-zero last PCA component is expected when every analyte is CLR-transformed.

## Working in this repo

- Tests, from PowerShell at the repo root:
  `$env:PYTHONPATH="."; conda run -n daily_driver pytest test/`
- The local env differs from the image (e.g. PaCMAP 0.8.0 vs 0.9.1, no `faiss-cpu`, redis-py
  3.5.3), so a passing run doesn't prove behaviour in the container.
- Don't run `black` with default settings on existing files: it rewrites many unrelated lines.
  `ruff check app test` has 4 older findings, plus the F403/F405 star-import ones in
  `pages/home.py`.
- The user runs the app (`docker-compose.smoke.yml`, port 8081); agents don't.
