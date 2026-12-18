# Candidate next steps

None started; confirm with the user before starting one. Current architecture is in
[codebase-map.md](codebase-map.md), traps in [GOTCHAS.md](GOTCHAS.md).

1. **Pending-change cues (UI/UX).** Suggested next. "Pending" means the Apply inputs on screen
   differ from the calculated state.
   a) Change the colour of "Apply" (`apply-button`) while changes are pending, e.g. an analyte
   dropped but not yet run. b) Guard export with a popup while changes are pending.
   - Inputs: the `State`s of `process_working_data` (`feature-selection-dropdown`,
     `loc-id-dropdown`, `pmap-neighbors`, both date-filter pickers). The last-applied values are in
     the session doc's `plotting_data`; compare analytes and locations ignoring order.
   - `plotting_data` also holds upload defaults before the first Apply, and after a session load
     there are no results until Apply. Matching values alone don't mean "calculated".
   - A new custom group changes the dataset, so current results predate it.
   - Ask first: should the popup block or only warn, and which exports does it cover (zip, the two
     CSVs, save to Redis)?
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
  `ruff check` has 4 older findings.
- The user runs the app (`docker-compose.smoke.yml`, port 8081); agents don't.
