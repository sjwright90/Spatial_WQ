# Candidate next steps

None started; confirm with the user before starting one. Current architecture is in
[codebase-map.md](codebase-map.md), traps in [GOTCHAS.md](GOTCHAS.md).

1. **PCA/PaCMAP result cache.** Key `dr:{hash}` on df version, analytes, locations, neighbours,
   date range and seeds. Hook in at `StateStore.put_working/get_working`. The cache is derived, so
   eviction is safe.
2. **Provenance logging.** Export library versions, df hash and per-Apply parameters in the zip
   bundle (the user wants environment parameters stored; reproducibility is only guaranteed within
   one Docker image).
3. **Production Redis tuning.** `maxmemory 1gb` is a placeholder; size it from real parquet sizes.
   AOF is instance-wide, so `wq:*` is logged; a separate no-AOF Redis service is the alternative.
4. **Remove legacy JSON shims** (`pandas_to_json`/`json_to_pandas`,
   `SessionManager.add_custom_group`/`package_plotting_data`, JSON-string `DataPlotter` paths,
   `session_manager` imports in `app.py`). Tests still use them, so ask before changing assertions.
5. **Durable storage / multi-user (design only).** Goals: cheap persistence for a scale-to-zero
   deployment, several users per project and one user across projects, low implementation risk.
   Agreed direction: no RDBMS yet. Replace the backend behind
   `StateStore.save_snapshot/load_snapshot/list_snapshots` (parquet in object storage, or Postgres,
   preferred over SQLite for multiple workers). Needs real user identity first.
