# BUGS

Open bugs only. Delete an entry once fixed; move any lasting lesson to GOTCHAS.md.

## BUG-001: "Create group from selection" adds unselected rows to the dropdown

- **Status:** Open, root cause inferred and not reproduced. Agents must not launch the app (see CLAUDE.md).
- **Component:** `app/app.py`, callback `populate_custom_group_from_selection`

### Steps to reproduce (suspected)

1. Upload data and click Apply.
2. Lasso-select points on the map, or on one biplot.
3. Lasso-select points on the PCA or PaCMAP plot.
4. Click "Create group from selection".

### Expected

The `custom-group-assign-entity-dropdown` holds only the entities lasso-selected on the PCA or PaCMAP plot.

### Actual

The dropdown sometimes holds many more entities, possibly all of them.

### Suspected root cause

The callback reads `selectedData` from `map`, `pca-plot` and `pmap-plot` as `State` and **unions** all three. Dash does not clear a graph's `selectedData` when the user selects on another graph, or when figures are rebuilt by Apply. A stale selection on any graph is therefore still included.

The map is the worst case. Map points carry only `loc_id`, so the callback expands each selected site to every `entity_id` at that site (all sample dates).

Ruled out: `customdata` is built correctly (`[loc_id, entity_id]`, `plotting.py` `make_base_scatter_plot`). Loading arrows are annotations, not points. Date-Filter exclusion is already applied.

### Proposed fix

1. Remove the map from this callback: drop `State("map", "selectedData")`, the map branch, and its docstring text. Only the PCA and PaCMAP plots are in scope (user decision).
2. Make sure only one plot's selection is ever used. Options, simplest first:
   - **A. Clear the other plot.** A callback with both plots' `selectedData` as `Input`s uses `ctx.triggered_id` to set the *other* plot's `selectedData` to `None`. Guard against a feedback loop with `PreventUpdate` when the incoming value is empty. Check that the visual selection box also clears.
   - **B. Track the source.** A `dcc.Store("last-selection-source")` in `pages/home.py` records `ctx.triggered_id`, and the callback reads only that plot.
3. Optionally reset both `selectedData` values when `working-data` changes, so a selection can't outlive Apply.

### Acceptance criteria

- Selecting on one plot, then on the other, gives a dropdown containing only the latest selection.
- A selection made before Apply does not carry over after it.
- A map selection has no effect on the dropdown.
- Tests (no app launch): call the callback directly with fake `selectedData` (`{"points": [{"customdata": [loc_id, entity_id]}]}`) and assert the exact entity IDs. Test any new clear/track callback the same way.

### Notes

Changing callback inputs is a stop-and-confirm area. Get a short plan approved and work on a `fix/` branch, not `main`.
