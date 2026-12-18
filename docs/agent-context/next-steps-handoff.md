# Candidate next steps

None started; confirm with the user before starting one. Current architecture is in
[codebase-map.md](codebase-map.md), traps in [GOTCHAS.md](GOTCHAS.md).

1. **Pending-change cues (UI/UX).** "Pending" means the Apply inputs on screen (analytes,
   locations, neighbours, date filter) differ from the calculated state (`plotting_data`).
   a) Change the colour of "Apply" while changes are pending, e.g. an analyte dropped but not yet
   run. b) Guard export with a popup while changes are pending.
2. **Production Redis tuning.** `maxmemory 1gb` is a placeholder; size it from real parquet sizes.
   AOF is instance-wide, so `wq:*` is logged; a separate no-AOF Redis service is the alternative.
3. **Remove legacy JSON shims** (`pandas_to_json`/`json_to_pandas`,
   `SessionManager.add_custom_group`/`package_plotting_data`, JSON-string `DataPlotter` paths,
   `session_manager` imports in `app.py`). Tests still use them, so ask before changing assertions.
4. **Durable storage / multi-user (design only).** Goals: cheap persistence for a scale-to-zero
   deployment, several users per project and one user across projects, low implementation risk.
   Agreed direction: no RDBMS yet. Replace the backend behind
   `StateStore.save_snapshot/load_snapshot/list_snapshots` (parquet in object storage, or Postgres,
   preferred over SQLite for multiple workers). Needs real user identity first.
