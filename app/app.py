# %%
import base64
import io
import uuid
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple, Union

import dash
from dash.dependencies import ALL, Input, Output, State
from dash import ctx
from dash.exceptions import PreventUpdate
import dash_bootstrap_components as dbc
from dash import html, dcc
from flask import Flask

import pandas as pd

from src.plotting import make_map, empty_fig
from src.data_manager import DataPreprocessor, DataPlotter, SessionManager
from src.data_model import ROLE_REGISTRY, ColumnRole, ColumnMapping
from src.data_mapping import ValidationIssue

from src.data_process import (
    merge_color_overrides,
    build_color_mapping_export_df,
    build_custom_group_export_df,
    subset_df_dateRange,
)

# from src.compositional_data_functions import clr_transform_scale
from src.dimension_reduction_functions import process_dimension_reduction
from src.clustering_functions import process_clustering
from src.callbacks import callback_prevent_initial_output
from src.logging_config import configure_logging, get_logger
from src.error_handling import log_and_prevent_update, log_and_surface_error
from src.store_utils import load_store, dump_store
from src.pending import ApplyInputs, PendingStatus, pending_changes
from src.provenance import (
    METHOD_MANUAL,
    dataset_hash,
    describe_categories,
    summarize_kmeans_run,
)

from src.session_manager import (  # noqa: F401 - legacy hash-based helpers, no longer used by callbacks
    save_to_redis,
    load_from_redis,
    list_keys,
)
from src.state_store import (
    StateMissing,
    StateStore,
    RAW_TTL_SECONDS,
    get_state_store,
    reduction_cache_key,
)

from pages.home import (
    create_page_map,
    SIDEBAR_STYLE,
    SIDEBAR_HIDEN,
    CONTENT_STYLE,
    CONTENT_STYLE1,
    BUTTON_STYLE,
    APPLY_PENDING_STYLE,
)

configure_logging()
logger = get_logger(__name__)

# define the Flask server
server = Flask(__name__)
app = dash.Dash(__name__, server=server, external_stylesheets=[dbc.themes.BOOTSTRAP])

# Callable (not create_page_map()): Dash evaluates it per page load, so each
# browser tab gets its own `sid` and therefore its own server-side state.
app.layout = create_page_map


# ---- server-side state helpers --------------------------------------------
# dcc.Store payloads for session / meta-data / working-data are small
# `{"sid", "ver"}` tokens (see src/state_store.py). `ver` changes on every
# write so each token still fires every callback that Inputs on it.
SESSION_EXPIRED_MSG = "Session expired or was evicted - please re-upload your data."


def _store() -> StateStore:
    """Looked up per call (not bound at import) so tests can swap the store."""
    return get_state_store()


def _sid_of(token: Optional[Any]) -> Optional[str]:
    """The sid carried by a session/meta-data/working-data token, else None."""
    return token.get("sid") if isinstance(token, dict) else None


def _tokens(sid: str) -> Tuple[dict, dict]:
    """(session_token, meta_token) - fresh versions for a session-doc write."""
    return StateStore.new_token(sid), StateStore.new_token(sid)


def _resolve_meta(meta_data: Optional[Any]) -> Optional[dict]:
    """The `meta_data` dict behind a meta-data store value: a token (read it
    from the server-side session doc), or a legacy inline JSON string."""
    if meta_data is None:
        return None
    if isinstance(meta_data, str):
        return load_store(meta_data)
    return _store().get_session(meta_data["sid"])["meta_data"]


def _expired_alert() -> dbc.Alert:
    return dbc.Alert(SESSION_EXPIRED_MSG, color="warning", dismissable=True, duration=15000)


@app.callback(
    [
        Output("sidebar", "style"),
        Output("page-content", "style"),
        Output("side_click", "data"),
    ],
    [Input("btn_sidebar", "n_clicks")],
    [
        State("side_click", "data"),
    ],
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.sidebar", fallback=(dash.no_update,) * 3)
def toggle_sidebar(n: Optional[int], nclick: Optional[str]) -> Tuple[dict, dict, str]:
    """Collapse/expand the sidebar when its toggle button is clicked."""
    if n:
        if nclick == "SHOW":
            sidebar_style = SIDEBAR_HIDEN
            content_style = CONTENT_STYLE1
            cur_nclick = "HIDDEN"
        else:
            sidebar_style = SIDEBAR_STYLE
            content_style = CONTENT_STYLE
            cur_nclick = "SHOW"
    else:
        sidebar_style = SIDEBAR_STYLE
        content_style = CONTENT_STYLE
        cur_nclick = "SHOW"

    return sidebar_style, content_style, cur_nclick


# UPLOAD STEP 1: stage the raw CSV, open the column-mapping modal
# Computed once at import time from data_model.ROLE_REGISTRY; read-only for the
# lifetime of the process - safe to share across all users/sessions since it's
# never mutated in place.
_MAPPED_ROLE_SPECS = [spec for spec in ROLE_REGISTRY if spec.role != ColumnRole.GROUP_COLOR]


@app.callback(
    Output("raw-upload-store", "data"),
    Output("mapping-modal", "is_open"),
    Output({"type": "role-mapping", "role": ALL}, "options"),
    Output({"type": "role-mapping", "role": ALL}, "value"),
    Output("mapping-issues-container", "children", allow_duplicate=True),
    Output("mapping-issues-container", "is_open", allow_duplicate=True),
    Input("upload-data", "contents"),
    State("sid", "data"),
    prevent_initial_call=True,
)
def stage_raw_upload(
    contents: Optional[str],
    sid: Optional[str],
) -> Tuple[Optional[str], bool, List[list], List[Any], list, bool]:
    """Decode an uploaded CSV's header row and open the column-mapping modal
    with one dropdown per mapped role, populated with the file's columns.
    The CSV itself (base64 text) is staged server-side for confirm_mapping."""
    if contents is None or sid is None:
        raise PreventUpdate
    n_roles = len(_MAPPED_ROLE_SPECS)
    try:
        content_type, content_string = contents.split(",")
        decoded = base64.b64decode(content_string)
        columns = pd.read_csv(io.BytesIO(decoded), nrows=0).columns.to_list()
    except Exception as e:
        logger.warning("Could not parse uploaded file: %s", e)
        return (
            dash.no_update,
            True,  # keep the modal open so the user sees the error
            [dash.no_update] * n_roles,
            [dash.no_update] * n_roles,
            [html.Li(f"❌ Could not parse uploaded file: {e}")],
            True,
        )
    _store().put_bytes(sid, "raw", content_string.encode("ascii"), ttl=RAW_TTL_SECONDS)
    options = [{"label": col, "value": col} for col in columns]
    reset_values = [[] if spec.multi else None for spec in _MAPPED_ROLE_SPECS]
    return (
        dump_store({"columns": columns}),
        True,  # open the mapping modal
        [options] * n_roles,
        reset_values,
        [],
        False,
    )


# Rebuild the per-plotting-group color dropdowns whenever the plotting-group
# mapping changes, so users can optionally supply a predefined color column
# per group without hand-authoring a fixed number of color dropdowns.
@app.callback(
    Output("mapping-group-color-container", "children"),
    Input({"type": "role-mapping", "role": ColumnRole.PLOTTING_GROUP.value}, "value"),
    State("raw-upload-store", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.upload", fallback=[])
def update_group_color_dropdowns(
    plotting_groups: Optional[List[str]], raw_upload_data: Optional[str]
) -> list:
    """Render one optional color-column dropdown per mapped plotting group."""
    if not plotting_groups or raw_upload_data is None:
        return []
    raw = load_store(raw_upload_data)
    options = [{"label": col, "value": col} for col in raw["columns"]]
    return [
        html.Div(
            [
                html.P(f"Color column for '{group_col}' (optional)"),
                dcc.Dropdown(
                    id={"type": "group-color-mapping", "group": group_col},
                    options=options,
                    value=None,
                    multi=False,
                    placeholder="Auto-generate colors",
                ),
            ],
            style={"margin-bottom": "8px"},
        )
        for group_col in plotting_groups
    ]


def _validation_issues_to_list_items(issues: List[ValidationIssue]) -> List[html.Li]:
    """Render ValidationIssue objects as bulleted list items for the mapping modal."""
    return [
        html.Li(f"{'❌' if issue.severity == 'error' else '⚠️'} [{issue.field}] {issue.message}")
        for issue in issues
    ]


# UPLOAD STEP 2: user confirms their column mapping - build the session
@app.callback(
    Output("meta-data", "data"),
    Output("session", "data"),
    Output("working-data", "data", allow_duplicate=True),
    Output("global-alert-container", "children"),
    Output("mapping-modal", "is_open", allow_duplicate=True),
    Output("mapping-issues-container", "children", allow_duplicate=True),
    Output("mapping-issues-container", "is_open", allow_duplicate=True),
    Output("custom-color-overrides", "data", allow_duplicate=True),
    Input("confirm-mapping-button", "n_clicks"),
    State("raw-upload-store", "data"),
    State({"type": "role-mapping", "role": ALL}, "value"),
    State({"type": "role-mapping", "role": ALL}, "id"),
    State({"type": "group-color-mapping", "group": ALL}, "value"),
    State({"type": "group-color-mapping", "group": ALL}, "id"),
    State("sid", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.mapping", fallback=(dash.no_update,) * 8)
def confirm_mapping(
    n_clicks: Optional[int],
    raw_upload_data: Optional[str],
    role_values: List[Any],
    role_ids: List[dict],
    group_color_values: List[Optional[str]],
    group_color_ids: List[dict],
    sid: Optional[str],
) -> tuple:
    """Build a ColumnMapping from the modal's dropdowns, validate/ingest the
    upload via DataPreprocessor, write df/meta server-side, and emit tokens."""
    if raw_upload_data is None or sid is None:
        raise PreventUpdate

    try:
        content_string = _store().get_bytes(sid, "raw").decode("ascii")
    except StateMissing:
        logger.warning("Staged upload for sid %s expired before mapping was confirmed", sid)
        return (
            dash.no_update,
            dash.no_update,
            dash.no_update,
            _expired_alert(),
            True,
            [html.Li("❌ The staged upload expired - please upload the file again.")],
            True,
            dash.no_update,
        )
    role_value_map = {id_["role"]: value for id_, value in zip(role_ids, role_values)}
    group_colors = {
        id_["group"]: value for id_, value in zip(group_color_ids, group_color_values) if value
    }

    mapping = ColumnMapping(
        location_id=role_value_map.get(ColumnRole.LOCATION_ID.value),
        latitude=role_value_map.get(ColumnRole.LATITUDE.value),
        longitude=role_value_map.get(ColumnRole.LONGITUDE.value),
        plotting_groups=role_value_map.get(ColumnRole.PLOTTING_GROUP.value) or [],
        numeric_simple=role_value_map.get(ColumnRole.NUMERIC_SIMPLE.value) or [],
        numeric_clr=role_value_map.get(ColumnRole.NUMERIC_CLR.value) or [],
        date=role_value_map.get(ColumnRole.DATE.value) or None,
        marker_symbol=role_value_map.get(ColumnRole.MARKER_SYMBOL.value) or None,
        map_marker_size=role_value_map.get(ColumnRole.MAP_MARKER_SIZE.value) or None,
        group_colors=group_colors,
    )

    data_preprocessor = DataPreprocessor(content_string, mapping)
    issue_items = _validation_issues_to_list_items(data_preprocessor.validation.issues)

    if data_preprocessor.validation.has_errors:
        return (
            None,
            None,
            None,
            dash.no_update,
            True,  # keep the modal open so the user can fix the mapping
            issue_items,
            True,
            dash.no_update,
        )

    session_doc = data_preprocessor.get_session_doc()
    store = _store()
    store.put_df_master(
        sid, data_preprocessor.df_master, session_doc["meta_data"]["cols_key_meta"]["date"]
    )
    store.put_session(sid, session_doc)
    store.clear_working(sid)  # new upload invalidates any previous PCA/PaCMAP result
    store.delete(sid, "raw")
    store.clear_provenance(sid)
    store.append_provenance(
        sid,
        "upload",
        {
            "column_mapping": asdict(mapping),
            "upload_data_hash": session_doc["data_hash"]["data_hash"],
        },
    )
    session_token, meta_token = _tokens(sid)

    if data_preprocessor.validation.warnings:
        alert = dbc.Alert(
            "✅ Data loaded with warnings - see mapping details.",
            color="warning",
            dismissable=True,
            duration=10000,
        )
        # mapping-issues-container lives inside mapping-modal's body, so it's
        # invisible if the modal is closed - keep the modal open whenever
        # there are warnings to show. User can dismiss it manually once
        # they've reviewed the details (data is already loaded either way).
        keep_modal_open = True
    else:
        alert = dbc.Alert(
            "✅ All data QA/QC checks passed successfully!",
            color="success",
            dismissable=True,
            duration=5000,
        )
        keep_modal_open = False

    return (
        meta_token,
        session_token,
        None,  # clear working data on new upload
        alert,
        keep_modal_open,
        issue_items,  # warnings, if any, stay visible after closing
        bool(issue_items),
        None,  # new dataset: drop the previous upload's color overrides (matches session doc's {})
    )


# POPULATE SESSION LOAD OPTIONS
@app.callback(
    Output("user-redis-key-dropdown", "options"),
    Output("user-redis-key-dropdown", "value"),
    Input("button-list-redis-keys", "n_clicks"),
    State("user-session-id", "value"),
)
@log_and_prevent_update("app.callbacks.redis")
def update_redis_keys(n_clicks: Optional[int], session_id: Optional[str]) -> Any:
    """List saved Redis session names for the given user ID."""
    if n_clicks is None or session_id is None:
        return dash.no_update
    logger.info("Loading Redis keys for session: %s", session_id)
    keys = _store().list_snapshots(session_id)
    options = [{"label": key, "value": key} for key in keys]
    return options, options[0]["value"] if options else None


def _valid_snapshot_ids(session_id: str, key: str) -> bool:
    """':' delimits `session:{user}:{name}:{part}` Redis keys, so it can't appear in either."""
    return ":" not in session_id and ":" not in key


# IMPORT DATA FROM REDIS
@app.callback(
    Output("save-session-output", "children", allow_duplicate=True),
    Output("clear-save-output", "disabled", allow_duplicate=True),
    Output("session", "data", allow_duplicate=True),
    Output("meta-data", "data", allow_duplicate=True),
    Output("working-data", "data", allow_duplicate=True),
    Output("custom-color-overrides", "data", allow_duplicate=True),
    Input("redis-import-button", "n_clicks"),
    State("user-session-id", "value"),
    State("user-redis-key-dropdown", "value"),
    State("sid", "data"),
    prevent_initial_call=True,
)
@log_and_surface_error(
    "app.callbacks.redis",
    error_output_index=0,
    fallback=(False, dash.no_update, dash.no_update, dash.no_update, dash.no_update),
)
def load_session_data(
    n_clicks: Optional[int],
    session_id: Optional[str],
    key: Optional[str],
    sid: Optional[str],
) -> Tuple[str, bool, Any, Any, Any, Any]:
    """Copy a saved session (df + meta) into this page's server-side state and
    restore its saved color overrides. PCA/PaCMAP results are not saved - click
    Apply to recompute them."""
    no_change = (dash.no_update,) * 4
    if session_id is None or key is None or sid is None:
        return ("No session ID or key provided.", False, *no_change)
    logger.info("Loading session - User: %s, Session: %s", session_id, key)
    if not _valid_snapshot_ids(session_id, key) or not _store().load_snapshot(
        sid, session_id, key
    ):
        return (f"No session data found for user '{session_id}' with key '{key}'.", False, *no_change)
    logger.info("Session loaded successfully: %s", key)
    session_token, meta_token = _tokens(sid)
    overrides = _store().get_session(sid).get("custom_color_overrides") or {}
    return (
        f"Session '{key}' loaded for user '{session_id}'. Click Apply to rebuild the plots.",
        False,
        session_token,
        meta_token,
        None,
        dump_store(overrides),
    )


# STORE SESSION IN REDIS
@app.callback(
    Output("save-session-output", "children"),
    Output("clear-save-output", "disabled"),
    Input("redis-save-button", "n_clicks"),
    State("session", "data"),
    State("user-session-id", "value"),
    State("user-redis-key-text", "value"),
    State("sid", "data"),
    prevent_initial_call=True,
)
@log_and_surface_error("app.callbacks.redis", error_output_index=0, fallback=(False,))
def save_session_data_to_redis(
    n_clicks: Optional[int],
    session: Optional[dict],
    session_id: Optional[str],
    key: Optional[str],
    sid: Optional[str],
) -> Tuple[str, bool]:
    """Save the current session's df + meta to Redis under `session_id`/`key`."""
    if session is None or session_id is None or key is None or len(key) == 0 or sid is None:
        return "No session data to save or missing session ID/key.", False
    if not _valid_snapshot_ids(session_id, key):
        return "User ID and session name cannot contain ':'.", False
    logger.info("Saving session - User: %s, Session: %s", session_id, key)
    try:
        _store().save_snapshot(sid, session_id, key)
    except StateMissing:
        return SESSION_EXPIRED_MSG, False
    logger.info("Session saved successfully: %s", key)
    return (
        f"Session '{key}' saved successfully for user '{session_id}'.\nExpires in 1 week.",
        False,
    )


# DOWNLOAD SESSION AS A ZIP BUNDLE (df.parquet + meta.json)
@app.callback(
    Output("download-session-json", "data"),
    Input("export-session-request", "data"),
    State("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.redis")
def download_session_as_json(n_clicks: Optional[int], session: Optional[dict]) -> Any:
    """Offer the current session (df, meta, provenance; no PCA/PaCMAP results) as a .zip."""
    sid = _sid_of(session)
    if sid is None:
        return dash.no_update
    logger.info("Downloading session bundle...")
    try:
        bundle = _store().export_bundle(sid)
    except StateMissing:
        return dash.no_update
    return dcc.send_bytes(bundle, filename="session_data.zip")


# UPLOAD A SESSION ZIP BUNDLE
@app.callback(
    Output("session", "data", allow_duplicate=True),
    Output("meta-data", "data", allow_duplicate=True),
    Output("working-data", "data", allow_duplicate=True),
    Output("global-alert-container", "children", allow_duplicate=True),
    Output("custom-color-overrides", "data", allow_duplicate=True),
    Input("upload-session-bundle", "contents"),
    State("sid", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.redis", fallback=(dash.no_update,) * 5)
def upload_session_bundle(contents: Optional[str], sid: Optional[str]) -> tuple:
    """Unpack a downloaded session .zip into this page's server-side state.
    PCA/PaCMAP results aren't in the bundle - click Apply to recompute them."""
    if contents is None or sid is None:
        raise PreventUpdate
    try:
        data = base64.b64decode(contents.split(",", 1)[1])
        _store().import_bundle(sid, data)
    except Exception as e:  # bad zip / missing members / invalid parquet or JSON
        logger.warning("Could not import session bundle: %s", e)
        alert = dbc.Alert(
            f"❌ Could not load session bundle: {e}", color="danger", dismissable=True
        )
        return dash.no_update, dash.no_update, dash.no_update, alert, dash.no_update
    session_token, meta_token = _tokens(sid)
    overrides = _store().get_session(sid).get("custom_color_overrides") or {}
    alert = dbc.Alert(
        "✅ Session loaded. Click Apply to rebuild the plots.",
        color="success",
        dismissable=True,
        duration=10000,
    )
    return session_token, meta_token, None, alert, dump_store(overrides)


# CLEAR SAVE OUTPUT
@app.callback(
    Output("save-session-output", "children", allow_duplicate=True),
    Output("clear-save-output", "disabled", allow_duplicate=True),
    Input("clear-save-output", "n_intervals"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.redis", fallback=(dash.no_update,) * 2)
def clear_save_message(n: Optional[int]) -> Tuple[None, bool]:
    """Clear the save/load status message once its display interval elapses."""
    return None, True  # Clear and disable interval


# GENERATE DATA RANGE SLIDER
@app.callback(
    Output("date-range-slider", "min"),
    Output("date-range-slider", "max"),
    Output("date-range-slider", "marks"),
    Output("date-range-slider", "value"),
    Input("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.session", fallback=(0, 0, {}, [0, 0]))
def update_date_range_slider(
    session: Optional[dict],
) -> Tuple[int, int, dict, List[int]]:
    """Rebuild the date-range slider's bounds/marks from the mapped date column."""
    sid = _sid_of(session)
    if sid is None:
        return 0, 0, {}, [0, 0]
    store = _store()
    col_date = store.get_session(sid)["meta_data"]["cols_key_meta"]["date"]
    if not col_date:
        # No date column mapped - date-range filtering is disabled.
        return 0, 0, {}, [0, 0]
    df_master = store.get_df_master(sid, columns=[col_date])
    date_min = int(df_master[col_date].dt.year.min())
    date_max = int(df_master[col_date].dt.year.max())
    marks = {i: str(i) for i in range(date_min, date_max + 1, 5)}
    marks[date_max] = str(date_max)
    return date_min, date_max, marks, [date_min, date_max]


def _get_date_filter_bounds(sid: str, session: Dict[str, Any]) -> Optional[List[str]]:
    """Derive the mapped date column's actual [min, max] (as ISO date
    strings) from the sid's server-side df plus its already-loaded session
    doc, or None if no date column is mapped. Shared by update_date_filter_picker and
    update_date_filter_indicator so both always agree on the true bounds -
    neither depends on date-filter-bounds-store having already been written
    by the other callback, which Dash gives no ordering guarantee on since
    both fire independently off Input("session", "data")."""
    col_date = session["meta_data"]["cols_key_meta"]["date"]
    if not col_date:
        return None
    df_master = _store().get_df_master(sid, columns=[col_date])
    date_min = str(df_master[col_date].min().date())
    date_max = str(df_master[col_date].max().date())
    return [date_min, date_max]


# GENERATE UPSTREAM DATE-FILTER PICKER BOUNDS (distinct from the date-range
# "Mask" slider above, which only trims already-computed plot output)
@app.callback(
    Output("date-filter-bounds-store", "data"),
    Output("date-filter-start-picker", "date"),
    Output("date-filter-end-picker", "date"),
    Output("date-filter-start-picker", "disabled"),
    Output("date-filter-end-picker", "disabled"),
    Output("date-filter-hint", "children"),
    Input("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update(
    "app.callbacks.session", fallback=(None, None, None, True, True, "")
)
def update_date_filter_picker(session: Optional[dict]) -> tuple:
    """Rebuild the upstream date-Filter's available range from the mapped
    date column, restoring the last-Applied filter range from
    session["plotting_data"]["date_filter_range_dropdown_value"] if present
    (mirrors how feature/loc-id dropdowns restore their last-Applied value),
    else defaulting to the full range (no filter). The data's actual min/max
    is stashed in date-filter-bounds-store (for Reset) and shown as a hint,
    but not enforced as a hard constraint on the pickers - a typed/picked
    date outside it is accepted rather than silently reverted."""
    sid = _sid_of(session)
    if sid is None:
        return None, None, None, True, True, ""
    session = _store().get_session(sid)
    bounds = _get_date_filter_bounds(sid, session)
    if bounds is None:
        # No date column mapped - date filtering is disabled.
        return None, None, None, True, True, ""
    date_min, date_max = bounds
    persisted = session["plotting_data"].get("date_filter_range_dropdown_value")
    if persisted:
        start_date, end_date = persisted
    else:
        start_date, end_date = date_min, date_max
    hint = f"Data available: {date_min} to {date_max}"
    return bounds, start_date, end_date, False, False, hint


# RESET DATE FILTER TO FULL RANGE
@app.callback(
    Output("date-filter-start-picker", "date", allow_duplicate=True),
    Output("date-filter-end-picker", "date", allow_duplicate=True),
    Input("date-filter-reset-button", "n_clicks"),
    State("date-filter-bounds-store", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.session", fallback=(dash.no_update, dash.no_update))
def reset_date_filter(n_clicks: Optional[int], bounds: Optional[list]) -> tuple:
    """Reset the upstream date Filter to the full available range (no filtering)."""
    if not bounds:
        return dash.no_update, dash.no_update
    date_min, date_max = bounds
    return date_min, date_max


# DATE-FILTER "PENDING"/"ACTIVE" INDICATOR
@app.callback(
    Output("date-filter-indicator", "children"),
    Input("date-filter-start-picker", "date"),
    Input("date-filter-end-picker", "date"),
    Input("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.session", fallback="")
def update_date_filter_indicator(
    start_date: Optional[str],
    end_date: Optional[str],
    session: Optional[dict],
) -> Union[str, dbc.Badge]:
    """Show "Date filter pending" when the live pickers differ from what's
    actually Applied (session["plotting_data"]["date_filter_range_dropdown_value"]),
    or "Date filter active" once a narrower-than-full range has been Applied
    and the pickers still match it. Session is watched (not just the picker
    props) so the badge actually flips right after clicking Apply, rather
    than only reacting to further picker edits. Bounds are derived directly
    from `session` via `_get_date_filter_bounds` (same helper
    update_date_filter_picker uses) rather than read from
    date-filter-bounds-store, since Dash gives no ordering guarantee between
    the two callbacks that both fire off Input("session", "data")."""
    sid = _sid_of(session)
    if not start_date or not end_date or sid is None:
        return ""
    session = _store().get_session(sid)
    bounds = _get_date_filter_bounds(sid, session)
    if bounds is None:
        return ""
    date_min, date_max = bounds
    applied = session["plotting_data"].get("date_filter_range_dropdown_value")
    applied_start, applied_end = applied if applied else (date_min, date_max)

    if [start_date, end_date] != [applied_start, applied_end]:
        return dbc.Badge(
            f"Date filter pending: {start_date} to {end_date} - click Apply to use it",
            color="warning",
            className="mb-2",
        )
    if applied and (applied_start > date_min or applied_end < date_max):
        return dbc.Badge(
            f"Date filter active: {applied_start} to {applied_end}",
            color="success",
            className="mb-2",
        )
    return ""


# GENERATE DROPDOWNS FOR GROUPS
@app.callback(
    [
        Output("map-group-dropdown", "options"),
        Output("map-group-dropdown", "value"),
        Output("plot-group-dropdown-1", "options"),
        Output("plot-group-dropdown-1", "value"),
        Output("plot-group-dropdown-2", "options"),
        Output("plot-group-dropdown-2", "value"),
        Output("feature-selection-dropdown", "options"),
        Output("feature-selection-dropdown", "value"),
        Output("loc-id-dropdown", "options"),
        Output("loc-id-dropdown", "value"),
        Output("pmap-neighbors", "value"),
    ],
    Input("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.session", fallback=([],) * 11)
def update_dropdowns(session: Optional[dict]) -> tuple:
    """Populate every plotting/feature/location dropdown from the session's
    remembered plotting_data defaults."""
    sid = _sid_of(session)
    if sid is None:
        return [], [], [], [], [], [], [], [], [], [], []
    plotting_data = _store().get_session(sid)["plotting_data"]
    return (
        plotting_data["map_group_dropdown_options"],
        plotting_data["map_group_dropdown_value"],
        plotting_data["plot_group_dropdown_1_options"],
        plotting_data["plot_group_dropdown_1_value"],
        plotting_data["plot_group_dropdown_2_options"],
        plotting_data["plot_group_dropdown_2_value"],
        plotting_data["feature_selection_dropdown_options"],
        plotting_data["feature_selection_dropdown_value"],
        plotting_data["loc_id_dropdown_options"],
        plotting_data["loc_id_dropdown_value"],
        plotting_data["pmap_neighbors"],  # Default value for neighbors
    )


# COLOR PICKER: open the modal, populate the group dropdown
@app.callback(
    Output("color-picker-group-dropdown", "options"),
    Output("color-picker-group-dropdown", "value"),
    Output("color-picker-modal", "is_open"),
    Input("open-color-picker-button", "n_clicks"),
    State("meta-data", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.color_picker", fallback=([], None, False))
def populate_color_picker_group_dropdown(
    n_clicks: Optional[int], meta_data: Optional[Any]
) -> Tuple[list, Optional[str], bool]:
    """Populate the color-picker's group dropdown with every active plotting
    group (including user-created custom groups) and open the modal."""
    if meta_data is None:
        raise PreventUpdate
    meta_data = _resolve_meta(meta_data)
    plotting_groups = meta_data["cols_key_meta"]["plotting_groups"]
    return plotting_groups, None, True


def _color_swatch_row(value: Any, hex_color: str) -> html.Div:
    """One labeled `<input type="color">` row for the color-picker modal.
    dash.html has no Input component (that's dcc.Input, which renders a real
    `<input>` tag and does accept type="color" - html.Button/html.Span etc.
    are the only interactive dash.html elements)."""
    return html.Div(
        [
            html.Span(str(value), style={"margin-right": "8px"}),
            dcc.Input(
                type="color",
                id={"type": "color-swatch-input", "value": str(value)},
                value=hex_color,
            ),
        ],
        style={"margin-bottom": "4px"},
    )


# COLOR PICKER: render one swatch row per category value of the selected group
@app.callback(
    Output("color-picker-value-list", "children"),
    Input("color-picker-group-dropdown", "value"),
    State("meta-data", "data"),
    State("custom-color-overrides", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.color_picker", fallback=[])
def populate_color_picker_value_list(
    group_col: Optional[str], meta_data: Optional[Any], custom_color_overrides: Optional[str]
) -> list:
    """Render a color-input row per value of the selected plotting group,
    pre-filled with its effective (override-merged) color."""
    if not group_col or meta_data is None:
        return []
    meta_data = _resolve_meta(meta_data)
    overrides = load_store(custom_color_overrides) or {}
    default_colors = meta_data["dict_generic_colors"].get(group_col, {})
    effective_colors = merge_color_overrides({group_col: default_colors}, overrides)[group_col]
    return [
        _color_swatch_row(value, hex_color)
        for value, hex_color in sorted(effective_colors.items(), key=lambda kv: str(kv[0]))
    ]


# COLOR PICKER: commit the picked hex colors into session["custom_color_overrides"]
@app.callback(
    Output("session", "data", allow_duplicate=True),
    Output("custom-color-overrides", "data", allow_duplicate=True),
    Output("color-picker-modal", "is_open", allow_duplicate=True),
    Input("apply-color-overrides-button", "n_clicks"),
    State("color-picker-group-dropdown", "value"),
    State({"type": "color-swatch-input", "value": ALL}, "value"),
    State({"type": "color-swatch-input", "value": ALL}, "id"),
    State("session", "data"),
    State("custom-color-overrides", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.color_picker", fallback=(dash.no_update,) * 3)
def apply_color_overrides(
    n_clicks: Optional[int],
    group_col: Optional[str],
    swatch_values: List[str],
    swatch_ids: List[dict],
    session: Optional[dict],
    custom_color_overrides: Optional[str],
) -> Tuple[dict, str, bool]:
    """Write the modal's current swatch values into
    session["custom_color_overrides"][group_col] and close the modal."""
    sid = _sid_of(session)
    if not group_col or sid is None:
        raise PreventUpdate
    store = _store()
    session_doc = store.get_session(sid)
    overrides = load_store(custom_color_overrides) or {}
    group_overrides = dict(overrides.get(group_col, {}))
    for id_, hex_color in zip(swatch_ids, swatch_values):
        group_overrides[id_["value"]] = hex_color
    overrides[group_col] = group_overrides
    session_doc["custom_color_overrides"] = overrides
    store.put_session(sid, session_doc)
    logger.info("Applied %d color override(s) for group '%s'", len(group_overrides), group_col)
    return StateStore.new_token(sid), dump_store(overrides), False


# COLOR PICKER: reset a group's colors back to the auto-generated/predefined defaults
@app.callback(
    Output("session", "data", allow_duplicate=True),
    Output("custom-color-overrides", "data", allow_duplicate=True),
    Output("color-picker-value-list", "children", allow_duplicate=True),
    Input("reset-color-overrides-button", "n_clicks"),
    State("color-picker-group-dropdown", "value"),
    State("meta-data", "data"),
    State("session", "data"),
    State("custom-color-overrides", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.color_picker", fallback=(dash.no_update,) * 3)
def reset_color_overrides(
    n_clicks: Optional[int],
    group_col: Optional[str],
    meta_data: Optional[Any],
    session: Optional[dict],
    custom_color_overrides: Optional[str],
) -> Tuple[dict, str, list]:
    """Drop `group_col`'s entry from custom_color_overrides, falling back to
    the default palette, and re-render the now-unoverridden swatch rows."""
    sid = _sid_of(session)
    if not group_col or sid is None or meta_data is None:
        raise PreventUpdate
    store = _store()
    session_doc = store.get_session(sid)
    meta_data = session_doc["meta_data"]
    overrides = load_store(custom_color_overrides) or {}
    overrides.pop(group_col, None)
    session_doc["custom_color_overrides"] = overrides
    store.put_session(sid, session_doc)
    default_colors = meta_data["dict_generic_colors"].get(group_col, {})
    rows = [
        _color_swatch_row(value, hex_color)
        for value, hex_color in sorted(default_colors.items(), key=lambda kv: str(kv[0]))
    ]
    logger.info("Reset color overrides for group '%s'", group_col)
    return StateStore.new_token(sid), dump_store(overrides), rows


# GENERATE THE MAP
@app.callback(
    Output("map", "figure", allow_duplicate=True),
    [Input("map-group-dropdown", "value")],
    [Input("meta-data", "data")],
    State("map-relayout-store", "data"),
    State("custom-color-overrides", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.map", fallback=empty_fig())
@callback_prevent_initial_output
def update_map(
    map_group: Optional[str],
    meta_data: Optional[Any],
    relayoutData: Optional[dict],
    custom_color_overrides: Optional[str],
) -> Any:
    """Rebuild the map figure for the selected plotting group, preserving the
    user's current pan/zoom state where possible.

    Does NOT take custom-color-overrides as an Input - that used to trigger
    this callback directly so the map recolored instantly on Apply/Reset,
    but every color change then rebuilt the whole figure on a trigger other
    than "map-group-dropdown", which skipped the relayoutData-reapply
    branch below and reset the view. Instant
    recoloring is handled by `patch_map_colors` below via an in-place
    `dash.Patch()` that never touches `layout.map`. But `update_map` can
    still be triggered by something other than a deliberate color change
    (e.g. `update_dropdowns` rewriting "map-group-dropdown"'s value in
    reaction to an unrelated "session" write - color overrides live in
    session too) and rebuild the figure from `meta_data["dict_generic_colors"]`
    alone, which would otherwise silently drop any applied override the
    instant that happens. Reading `custom_color_overrides` as a State (not
    an Input) here keeps every full rebuild override-correct without
    reintroducing this as a pan/zoom-resetting trigger.
    """
    if meta_data is None or not map_group:
        return empty_fig()
    # find what is triggering the callback
    ctx_call = ctx.triggered_id

    meta_data = _resolve_meta(meta_data)

    df_coords = pd.read_json(io.StringIO(meta_data["df_coordinate"]))

    col_color = map_group
    default_colors = meta_data["dict_generic_colors"].get(col_color)
    if default_colors is None:
        # Stale/mismatched dropdown state (e.g. group renamed after this
        # dropdown's options were last built) - fall back to an
        # auto-generated palette instead of KeyError-ing.
        logger.debug("No color mapping found for group '%s'; using default palette", col_color)
        color_discrete_map = None
    else:
        overrides = load_store(custom_color_overrides) or {}
        color_discrete_map = merge_color_overrides({col_color: default_colors}, overrides).get(
            col_color
        )
    dict_kwargs_map = {
        "color": col_color,
        "color_discrete_map": color_discrete_map,
        "custom_data": meta_data["cols_key_meta"]["loc_id"],
        "hover_name": meta_data["cols_key_meta"]["loc_id"],
    }
    fig = make_map(df_coords, **dict_kwargs_map)
    if ctx_call == "map-group-dropdown" and relayoutData:
        allowed_relayout_keys = {
            "map.center",
            "map.zoom",
            "map.bearing",
            "map.pitch",
        }
        relayoutData = {k: v for k, v in relayoutData.items() if k in allowed_relayout_keys}
        if relayoutData:
            fig.update_layout(relayoutData)
    return fig


# LIVE-RECOLOR THE MAP ON COLOR-OVERRIDE APPLY/RESET, WITHOUT TOUCHING PAN/ZOOM
@app.callback(
    Output("map", "figure", allow_duplicate=True),
    Input("custom-color-overrides", "data"),
    State("map-group-dropdown", "value"),
    State("meta-data", "data"),
    State("map", "figure"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.map", fallback=dash.no_update)
def patch_map_colors(
    custom_color_overrides: Optional[str],
    map_group: Optional[str],
    meta_data: Optional[Any],
    current_fig: Optional[dict],
) -> Any:
    """Patch each trace's `marker.color` in place when a color override is
    applied/reset, instead of rebuilding the figure via `update_map` - a
    `dash.Patch()` only ever touches the `data` (trace) keys it's given, so
    `layout.map` (center/zoom/bearing/pitch) is left completely untouched
    and the user's current pan/zoom survives.
    """
    if not map_group or meta_data is None or not current_fig:
        raise PreventUpdate
    meta_data = _resolve_meta(meta_data)
    overrides = load_store(custom_color_overrides) or {}
    default_colors = meta_data["dict_generic_colors"].get(map_group, {})
    effective_colors = merge_color_overrides({map_group: default_colors}, overrides).get(
        map_group, {}
    )
    # Trace names are always strings (Plotly stringifies them); the
    # category values keying dict_generic_colors/overrides may not be
    # (int/float categories survive the JSON round trip as their original
    # type), so compare on the string form both ways.
    effective_colors = {str(value): hex_color for value, hex_color in effective_colors.items()}

    patched_fig = dash.Patch()
    for idx, trace in enumerate(current_fig.get("data", [])):
        hex_color = effective_colors.get(str(trace.get("name")))
        if hex_color is not None:
            patched_fig["data"][idx]["marker"]["color"] = hex_color
    return patched_fig


# STORE THE MAP RELAYOUT DATA
@app.callback(
    Output("map-relayout-store", "data"),
    Input("map", "relayoutData"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.map")
def store_map_relayout_data(relayoutData: Optional[dict]) -> Any:
    """Remember the map's current pan/zoom/bearing/pitch across re-renders."""
    if relayoutData is None:
        return dash.no_update
    return relayoutData


# PROCESS WORKING DATA
@app.callback(
    Output("working-data", "data"),
    Output("session", "data", allow_duplicate=True),
    Output("global-alert-container", "children", allow_duplicate=True),
    [
        Input(component_id="apply-button", component_property="n_clicks"),
    ],
    [
        State("session", "data"),
        State(component_id="feature-selection-dropdown", component_property="value"),
        State(component_id="loc-id-dropdown", component_property="value"),
        State(component_id="pmap-neighbors", component_property="value"),
        State("map-group-dropdown", "value"),
        State("plot-group-dropdown-1", "value"),
        State("plot-group-dropdown-2", "value"),
        State("date-filter-start-picker", "date"),
        State("date-filter-end-picker", "date"),
    ],
    prevent_initial_call=True,
)
@callback_prevent_initial_output
def process_working_data(
    n_clicks: Optional[int],
    session: Optional[dict],
    feature_selection: Optional[List[str]],
    loc_id_selection: Optional[List[str]],
    n_neighbors: Optional[int],
    map_group: Optional[str],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
    date_filter_start: Optional[str],
    date_filter_end: Optional[str],
) -> Tuple[Optional[dict], Any, Any]:
    """Run PCA/PaCMAP on the selected analytes/locations and store the results
    server-side, emitting new working-data/session tokens."""
    sid = _sid_of(session)
    if sid is None:
        return None, dash.no_update, dash.no_update
    if not feature_selection or not loc_id_selection:
        return None, dash.no_update, dash.no_update

    store = _store()
    try:
        session_doc = store.get_session(sid)
        meta_data = session_doc["meta_data"]
        df_master = store.get_df_master(sid)
    except StateMissing:
        logger.warning("Apply on expired session %s", sid)
        return None, dash.no_update, _expired_alert()

    if not isinstance(n_neighbors, int) or not (1 <= n_neighbors < len(df_master)):
        logger.warning(
            "Invalid pmap-neighbors=%r for %d row(s); skipping dimension reduction",
            n_neighbors,
            len(df_master),
        )
        return None, dash.no_update, dash.no_update

    cols_meta = meta_data["cols_key_plot"]["meta"]
    cols_numeric_simple = meta_data["cols_key_plot"]["numeric_simple"]
    cols_numeric_clr = meta_data["cols_key_plot"]["numeric_clr"]
    col_loc_id = meta_data["cols_key_meta"]["loc_id"]
    col_date = meta_data["cols_key_meta"]["date"]
    date_filter_range = (
        [date_filter_start, date_filter_end] if date_filter_start and date_filter_end else None
    )
    # Analyte and location order don't affect the result, so sort them
    df_bytes = store.get_bytes(sid, "df")
    cache_key = reduction_cache_key(
        df_bytes,
        {
            "col_loc_id": col_loc_id,
            "col_date": col_date,
            "cols_meta": cols_meta,
            "cols_numeric_simple": cols_numeric_simple,
            "cols_numeric_clr": cols_numeric_clr,
            "features": sorted(feature_selection),
            "loc_ids": sorted(map(str, loc_id_selection)),
            "n_neighbors": n_neighbors,
            "date_range": date_filter_range,
        },
    )
    cache_hit = store.restore_reduction(sid, cache_key)
    if cache_hit:
        logger.info("PCA/PaCMAP cache hit (%s)", cache_key[:12])
    else:
        logger.info("PCA/PaCMAP cache miss (%s); computing", cache_key[:12])
        fit_info: dict = {}
        plot_components_pca, plot_components_pmap = process_dimension_reduction(
            df_master,
            col_loc_id,
            cols_meta,
            cols_numeric_simple,
            cols_numeric_clr,
            feature_selection,
            loc_id_selection,
            n_neighbors,
            col_date=col_date,
            date_range=date_filter_range,
            fit_info=fit_info,
            embedding_cache=store,
        )
        store.put_working(
            sid,
            plot_components_pca[0],
            plot_components_pca[1],
            plot_components_pca[2],
            plot_components_pmap,
            col_date,
            fit_info,
        )
        store.save_reduction(sid, cache_key)
    dct_plotting_data = {
        "feature_selection_dropdown_value": feature_selection,
        "loc_id_dropdown_value": loc_id_selection,
        "date_filter_range_dropdown_value": date_filter_range,
        "map_group_dropdown_value": map_group,
        "plot_group_dropdown_1_value": plot_group_1,
        "plot_group_dropdown_2_value": plot_group_2,
        "pmap_neighbors": n_neighbors,
    }
    session_doc["plotting_data"].update(dct_plotting_data)
    store.put_session(sid, session_doc)
    applied = ApplyInputs(feature_selection, loc_id_selection, n_neighbors, date_filter_range)
    store.put_applied(sid, {**asdict(applied), "dataset_sha256": dataset_hash(df_bytes)})
    store.append_provenance(
        sid,
        "apply",
        {
            "analytes": feature_selection,
            "locations": loc_id_selection,
            "date_filter": date_filter_range,
            "n_neighbors": n_neighbors,
            "cache_hit": cache_hit,
            "fit": store.get_fit_info(sid),
        },
    )
    return StateStore.new_token(sid), StateStore.new_token(sid), dash.no_update


# populate the PCA X/Y component dropdowns from however many PCs were computed
@app.callback(
    Output("pca-x-component", "options"),
    Output("pca-x-component", "value"),
    Output("pca-y-component", "options"),
    Output("pca-y-component", "value"),
    Input("working-data", "data"),
    State("pca-x-component", "value"),
    State("pca-y-component", "value"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.plotting", fallback=([], "PC1", [], "PC2"))
def update_pca_component_dropdowns(
    working_data: Optional[dict],
    current_x: Optional[str],
    current_y: Optional[str],
) -> tuple:
    """Repopulate the PCA X/Y axis dropdowns whenever working-data is
    rebuilt, from however many components `process_dimension_reduction`
    actually computed. Keeps the user's current selection if it's still
    valid (e.g. re-running with the same analytes), otherwise falls back to
    PC1/PC2."""
    sid = _sid_of(working_data)
    if sid is None:
        raise PreventUpdate
    ldg_df = _store().get_df(sid, "dr:ldg")
    components = sorted(
        (c for c in ldg_df.columns if c != "metals"), key=lambda c: int(c[2:])
    )
    options = [{"label": c, "value": c} for c in components]
    x_value = current_x if current_x in components else components[0]
    y_default = components[1] if len(components) > 1 else components[0]
    y_value = current_y if current_y in components else y_default
    return options, x_value, options, y_value


# grab the selected data from the map and update the loc_id-dropdown
@app.callback(
    Output("loc-id-dropdown", "value", allow_duplicate=True),
    Input("map-selected-snapshot", "n_clicks"),
    State("map", "selectedData"),
    State("meta-data", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.map", fallback=[])
def update_loc_id_dropdown(
    n_clicks: Optional[int], selectedData: Optional[dict], meta_data: Optional[Any]
) -> List[str]:
    """Sync the location-ID dropdown to the map's current lasso/box selection."""
    if selectedData is None:
        if meta_data is None:
            return []
        return _resolve_meta(meta_data)["loc_id_all"]
    selected_loc_ids = []
    for point in selectedData.get("points", []):
        customdata = point.get("customdata")
        if not customdata:
            logger.debug("Selected map point missing customdata; skipping")
            continue
        selected_loc_ids.append(customdata[0])
    return selected_loc_ids


def _build_entity_dropdown_options(
    df_master: pd.DataFrame, loc_id_col: str, entity_id_col: str, date_col: Optional[str]
) -> List[dict]:
    """`{label: "loc_id (date)", value: entity_id}` per row - the assignment
    dropdown's option list for the custom-group-creation modal."""
    if date_col:
        labels = df_master[loc_id_col].astype(str) + " (" + df_master[date_col].astype(str) + ")"
    else:
        labels = df_master[loc_id_col].astype(str)
    return [
        {"label": label, "value": entity_id}
        for label, entity_id in zip(labels, df_master[entity_id_col])
    ]


def _render_custom_group_preview(draft: Dict[str, List[str]]) -> List[html.P]:
    """`"CategoryA: 12 sample(s)"` per committed category in the draft."""
    return [html.P(f"{name}: {len(ids)} sample(s)") for name, ids in draft.items()]


# CUSTOM GROUP: manual entry - open the panel, list every entity ID
@app.callback(
    Output("custom-group-modal", "is_open", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "options"),
    Output("custom-group-assign-entity-dropdown", "value"),
    Output("custom-group-draft", "data"),
    Output("custom-group-categories-preview", "children"),
    Input("open-custom-group-button", "n_clicks"),
    State("session", "data"),
    State("custom-group-draft", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.custom_group", fallback=(dash.no_update,) * 5)
def open_blank_custom_group_modal(
    n_clicks: Optional[int], session: Optional[dict], existing_draft: Optional[dict]
) -> tuple:
    """Open the custom-group panel with an empty pending selection.

    Preserves any already-committed categories in `existing_draft` - this is
    just "(re)open the panel", not "start over". The draft only actually
    resets on Cancel/Finish (see cancel_custom_group_modal/
    finalize_custom_group).
    """
    sid = _sid_of(session)
    if sid is None:
        raise PreventUpdate
    store = _store()
    session = store.get_session(sid)
    meta_data = session["meta_data"]
    cols_key_meta = meta_data["cols_key_meta"]
    df_master = store.get_df_master(sid)
    # Restrict to the last-Applied date Filter, same as process_dimension_reduction/
    # process_clustering, so a manual assignment can never target an entity the
    # Filter excluded (see design decision on export-marker precedence).
    date_filter_range = session["plotting_data"].get("date_filter_range_dropdown_value")
    df_master = subset_df_dateRange(df_master, cols_key_meta["date"], date_filter_range)
    options = _build_entity_dropdown_options(
        df_master, cols_key_meta["loc_id"], cols_key_meta["entity_id"], cols_key_meta["date"]
    )
    draft = existing_draft or {}
    return True, options, [], draft, _render_custom_group_preview(draft)


# CUSTOM GROUP: remember only the latest biplot lasso. Dash keeps a graph's
# selectedData across redraws and selections on other graphs, so it can't be read
# directly. Every non-selection Input here mirrors a biplot redraw trigger.
@app.callback(
    Output("plot-selection-store", "data"),
    Input("pca-plot", "selectedData"),
    Input("pmap-plot", "selectedData"),
    Input("working-data", "data"),
    Input("map", "selectedData"),
    Input("plot-group-dropdown-1", "value"),
    Input("plot-group-dropdown-2", "value"),
    Input("date-range-slider", "value"),
    Input("custom-color-overrides", "data"),
    Input("pca-x-component", "value"),
    Input("pca-y-component", "value"),
    State("plot-selection-store", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.custom_group", fallback=None)
def track_plot_selection(
    pca_selected: Optional[dict],
    pmap_selected: Optional[dict],
    working_data: Optional[dict],
    map_selected: Optional[dict],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
    date_range: Optional[List[int]],
    custom_color_overrides: Optional[str],
    pca_x_component: Optional[str],
    pca_y_component: Optional[str],
    current: Optional[dict],
) -> Optional[dict]:
    """Store `{plot, entity_ids}` for the biplot just lassoed; `None` once
    that biplot is redrawn (the selection box is no longer visible)."""
    plot_id = ctx.triggered_id
    if plot_id not in ("pca-plot", "pmap-plot"):
        # An axis change redraws only PCA, so a PaCMAP selection stays on screen
        axis_only = set(ctx.triggered_prop_ids.values()) <= _PCA_AXIS_IDS
        if axis_only and current and current["plot"] == "pmap-plot":
            raise PreventUpdate
        return None
    selected = pca_selected if plot_id == "pca-plot" else pmap_selected
    entity_ids = [
        point["customdata"][1]
        for point in (selected or {}).get("points", [])
        if point.get("customdata") and len(point["customdata"]) > 1
    ]
    if entity_ids:
        return {"plot": plot_id, "entity_ids": entity_ids}
    # Deselecting the older plot must not drop the newer plot's selection
    if current and current["plot"] != plot_id:
        raise PreventUpdate
    return None


# CUSTOM GROUP: pre-populate the assignment dropdown from a biplot lasso select
@app.callback(
    Output("custom-group-modal", "is_open", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "options", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "value", allow_duplicate=True),
    Output("custom-group-draft", "data", allow_duplicate=True),
    Output("custom-group-categories-preview", "children", allow_duplicate=True),
    Input("create-group-from-selection-button", "n_clicks"),
    State("plot-selection-store", "data"),
    State("session", "data"),
    State("custom-group-draft", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.custom_group", fallback=(dash.no_update,) * 5)
def populate_custom_group_from_selection(
    n_clicks: Optional[int],
    plot_selection: Optional[dict],
    session: Optional[dict],
    existing_draft: Optional[dict],
) -> tuple:
    """Open the custom-group panel pre-populated with the entity IDs of the
    latest PCA or PaCMAP lasso/box selection (see track_plot_selection).

    Since this panel is a non-blocking dbc.Offcanvas (not a dbc.Modal), the
    map/plots stay interactive while it's open - the user can lasso, commit a
    category, lasso a different set of points, click this button again to
    load the new selection, and commit another category, repeating as many
    times as needed. `existing_draft` (already-committed categories) is
    preserved across every call - only the pending (uncommitted) selection in
    the dropdown is replaced. Map selections are deliberately ignored.
    """
    sid = _sid_of(session)
    if sid is None:
        raise PreventUpdate
    store = _store()
    session = store.get_session(sid)
    meta_data = session["meta_data"]
    cols_key_meta = meta_data["cols_key_meta"]
    loc_id_col = cols_key_meta["loc_id"]
    entity_id_col = cols_key_meta["entity_id"]
    date_col = cols_key_meta["date"]
    df_master = store.get_df_master(sid)
    # Restrict to the last-Applied date Filter (see open_blank_custom_group_modal) -
    # a lasso selection may visually include Filter-excluded points (the plots
    # aren't Filter-aware), but they silently drop out of df_master here and so
    # can never be assigned to a category.
    date_filter_range = session["plotting_data"].get("date_filter_range_dropdown_value")
    df_master = subset_df_dateRange(df_master, date_col, date_filter_range)

    included = set(df_master[entity_id_col])
    # de-dupe, preserve order
    selected_entity_ids = [
        entity_id
        for entity_id in dict.fromkeys((plot_selection or {}).get("entity_ids", []))
        if entity_id in included
    ]

    options = _build_entity_dropdown_options(df_master, loc_id_col, entity_id_col, date_col)
    draft = existing_draft or {}
    return True, options, selected_entity_ids, draft, _render_custom_group_preview(draft)


# CUSTOM GROUP: commit a category name + its entity-ID selection into the draft
@app.callback(
    Output("custom-group-draft", "data", allow_duplicate=True),
    Output("custom-group-categories-preview", "children", allow_duplicate=True),
    Output("custom-group-category-name-input", "value", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "value", allow_duplicate=True),
    Input("custom-group-commit-category-button", "n_clicks"),
    State("custom-group-category-name-input", "value"),
    State("custom-group-assign-entity-dropdown", "value"),
    State("custom-group-draft", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.custom_group", fallback=(dash.no_update,) * 4)
def commit_category_to_draft(
    n_clicks: Optional[int],
    category_name: Optional[str],
    entity_ids: Optional[List[str]],
    draft: Optional[dict],
) -> Tuple[dict, list, None, list]:
    """Add/overwrite one category in the in-progress draft and clear the
    category-name/selection inputs so the user can add another."""
    if not category_name or not category_name.strip() or not entity_ids:
        raise PreventUpdate
    draft = draft or {}
    draft[category_name] = entity_ids
    return draft, _render_custom_group_preview(draft), None, []


# CUSTOM GROUP: finalize - create the column and assign every committed category
@app.callback(
    Output("session", "data", allow_duplicate=True),
    Output("meta-data", "data", allow_duplicate=True),
    Output("custom-group-modal", "is_open", allow_duplicate=True),
    Output("custom-group-draft", "data", allow_duplicate=True),
    Output("global-alert-container", "children", allow_duplicate=True),
    Input("custom-group-finalize-button", "n_clicks"),
    State("custom-group-name-input", "value"),
    State("custom-group-draft", "data"),
    State("session", "data"),
    prevent_initial_call=True,
)
@log_and_surface_error(
    "app.callbacks.custom_group",
    error_output_index=4,
    fallback=(dash.no_update, dash.no_update, dash.no_update, dash.no_update),
)
def finalize_custom_group(
    n_clicks: Optional[int],
    new_col_name: Optional[str],
    draft: Optional[dict],
    session: Optional[dict],
) -> Tuple[dict, dict, bool, dict, Any]:
    """Create the new group column from the draft's categories and populate
    every downstream dropdown/color dict with it."""
    if not new_col_name or not new_col_name.strip():
        return (
            dash.no_update,
            dash.no_update,
            dash.no_update,
            dash.no_update,
            dbc.Alert("Custom group name cannot be empty.", color="danger", dismissable=True),
        )
    if not draft:
        return (
            dash.no_update,
            dash.no_update,
            dash.no_update,
            dash.no_update,
            dbc.Alert(
                "Add at least one category before creating the group.",
                color="danger",
                dismissable=True,
            ),
        )

    sid = _sid_of(session)
    if sid is None:
        raise PreventUpdate
    store = _store()
    session_doc = store.get_session(sid)
    df_master = store.get_df_master(sid)
    hash_before = dataset_hash(store.get_bytes(sid, "df"))
    session_doc, df_master = SessionManager.add_custom_group_frame(
        session_doc, df_master, new_col_name.strip(), draft
    )
    store.put_df_master(sid, df_master, session_doc["meta_data"]["cols_key_meta"]["date"])
    store.put_session(sid, session_doc)
    clustering = store.get_clustering(sid)
    categories = describe_categories(draft, clustering and clustering["assignments"])
    used_kmeans = any(c["method"] != METHOD_MANUAL for c in categories)
    store.append_provenance(
        sid,
        "custom_group",
        {
            "name": new_col_name.strip(),
            "categories": categories,
            "kmeans_run": summarize_kmeans_run(clustering, categories) if used_kmeans else None,
            "dataset_sha256_before": hash_before,
        },
    )
    store.clear_clustering(sid)
    session_token, meta_token = _tokens(sid)
    alert = dbc.Alert(
        f"✅ Custom group '{new_col_name}' created. Click 'Apply' to include it in "
        "PCA/PaCMAP plots.",
        color="success",
        dismissable=True,
        duration=10000,
    )
    return session_token, meta_token, False, {}, alert


# CUSTOM GROUP: auto-generate categories via KMeans clustering, straight into the draft
@app.callback(
    Output("custom-group-modal", "is_open", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "options", allow_duplicate=True),
    Output("custom-group-assign-entity-dropdown", "value", allow_duplicate=True),
    Output("custom-group-draft", "data", allow_duplicate=True),
    Output("custom-group-categories-preview", "children", allow_duplicate=True),
    Output("global-alert-container", "children", allow_duplicate=True),
    Input("run-clustering-button", "n_clicks"),
    State("cluster-feature-space", "value"),
    State("cluster-n-clusters", "value"),
    State("session", "data"),
    prevent_initial_call=True,
)
@log_and_surface_error(
    "app.callbacks.custom_group",
    error_output_index=5,
    fallback=(dash.no_update,) * 5,
)
def run_clustering_into_draft(
    n_clicks: Optional[int],
    feature_space: Optional[str],
    n_clusters: Optional[int],
    session: Optional[dict],
) -> tuple:
    """Run KMeans on the analytes/locations currently applied to the
    PCA/PaCMAP plots and write the resulting clusters straight into the
    custom-group-draft as `{"Cluster 0": [entity_id, ...], ...}`, replacing
    any existing draft - this is a distinct "auto-generate a group" action
    from the manual lasso-select workflow, not an incremental addition to it.
    The user still reviews/renames the categories (and can rename the group
    column itself) before hitting Finalize, same as the manual flow.
    """
    sid = _sid_of(session)
    if sid is None:
        raise PreventUpdate

    store = _store()
    session = store.get_session(sid)
    meta_data = session["meta_data"]
    cols_key_meta = meta_data["cols_key_meta"]
    cols_key_plot = meta_data["cols_key_plot"]
    entity_id_col = cols_key_meta["entity_id"]
    date_col = cols_key_meta["date"]
    df_master = store.get_df_master(sid)

    # Same analytes/locations/date-Filter last applied to the PCA/PaCMAP
    # plots (not necessarily whatever the dropdowns/picker are currently
    # showing if the user hasn't hit Apply since changing them) - see
    # plotting_data.
    plotting_data = session["plotting_data"]
    feature_selection = plotting_data.get("feature_selection_dropdown_value") or []
    loc_id_selection = plotting_data.get("loc_id_dropdown_value") or []
    date_filter_range = plotting_data.get("date_filter_range_dropdown_value")

    fit_info: dict = {}
    df_clusters = process_clustering(
        df_master,
        cols_key_meta["loc_id"],
        entity_id_col,
        cols_key_plot["numeric_simple"],
        cols_key_plot["numeric_clr"],
        feature_selection,
        loc_id_selection,
        feature_space,
        n_clusters,
        col_date=date_col,
        date_range=date_filter_range,
        fit_info=fit_info,
    )
    assignments = {
        f"Cluster {label}": group[entity_id_col].tolist()
        for label, group in df_clusters.groupby("cluster")
    }
    store.put_clustering(
        sid,
        {
            "analytes": feature_selection,
            "locations": loc_id_selection,
            "date_filter": date_filter_range,
            "feature_space": feature_space,
            "n_clusters": n_clusters,
            "dataset_sha256": dataset_hash(store.get_bytes(sid, "df")),
            "fit": fit_info,
            "assignments": assignments,
        },
    )

    # Entity dropdown for any further manual adjustment in this same modal
    # session should also only offer Filter-included entities.
    df_master_filtered = subset_df_dateRange(df_master, date_col, date_filter_range)
    options = _build_entity_dropdown_options(
        df_master_filtered, cols_key_meta["loc_id"], entity_id_col, date_col
    )
    alert = dbc.Alert(
        f"✅ Generated {len(assignments)} cluster(s) from {len(df_clusters)} sample(s) - "
        "review/rename below, then Finish & Create Group.",
        color="success",
        dismissable=True,
        duration=10000,
    )
    return True, options, [], assignments, _render_custom_group_preview(assignments), alert


# CUSTOM GROUP: cancel out of the modal without creating anything
@app.callback(
    Output("custom-group-modal", "is_open", allow_duplicate=True),
    Output("custom-group-draft", "data", allow_duplicate=True),
    Input("custom-group-cancel-button", "n_clicks"),
    State("sid", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.custom_group", fallback=(dash.no_update,) * 2)
def cancel_custom_group_modal(
    n_clicks: Optional[int], sid: Optional[str] = None
) -> Tuple[bool, dict]:
    """Close the custom-group modal and discard its in-progress draft."""
    if sid is not None:
        _store().clear_clustering(sid)
    return False, {}


# EXPORT: color mapping CSV (ENTITY_ID -> CATEGORY_COL -> CATEGORY_VALUE -> CATEGORY_COLOR)
@app.callback(
    Output("download-color-mapping-csv", "data"),
    Input("export-colors-request", "data"),
    State("session", "data"),
    State("custom-color-overrides", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.export")
def download_color_mapping_csv(
    n_clicks: Optional[int], session: Optional[dict], custom_color_overrides: Optional[str]
) -> Any:
    """Export every row's effective (override-merged) color per plotting group."""
    sid = _sid_of(session)
    if sid is None:
        return dash.no_update
    store = _store()
    meta_data = store.get_session(sid)["meta_data"]
    overrides = load_store(custom_color_overrides) or {}
    effective_colors = merge_color_overrides(meta_data["dict_generic_colors"], overrides)
    df_master = store.get_df_master(sid)
    df_export = build_color_mapping_export_df(
        df_master,
        meta_data["cols_key_meta"]["plotting_groups"],
        meta_data["cols_key_meta"]["entity_id"],
        effective_colors,
    )
    logger.info("Downloading color mapping CSV (%d rows)", len(df_export))
    return dcc.send_data_frame(df_export.to_csv, "color_mapping.csv", index=False)


# EXPORT: custom group assignment CSV (ENTITY_ID -> LOCATION_ID -> DATE -> [custom columns...])
@app.callback(
    Output("download-custom-groups-csv", "data"),
    Input("export-groups-request", "data"),
    State("session", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.export")
def download_custom_groups_csv(n_clicks: Optional[int], session: Optional[dict]) -> Any:
    """Export the ENTITY_ID -> LOCATION_ID -> DATE -> custom-group-columns lookup."""
    sid = _sid_of(session)
    if sid is None:
        return dash.no_update
    store = _store()
    session = store.get_session(sid)
    meta_data = session["meta_data"]
    custom_group_columns = meta_data.get("custom_group_columns", [])
    if not custom_group_columns:
        logger.warning("Download custom groups CSV requested but no custom groups exist yet.")
        return dash.no_update
    cols_key_meta = meta_data["cols_key_meta"]
    df_master = store.get_df_master(sid)
    date_filter_range = session["plotting_data"].get("date_filter_range_dropdown_value")
    df_export = build_custom_group_export_df(
        df_master,
        cols_key_meta["entity_id"],
        cols_key_meta["loc_id"],
        cols_key_meta["date"],
        custom_group_columns,
        date_filter_range=date_filter_range,
    )
    logger.info("Downloading custom groups CSV (%d rows)", len(df_export))
    return dcc.send_data_frame(df_export.to_csv, "custom_groups.csv", index=False)


# PENDING CHANGES: highlight Apply, and guard the downloads
_EXPORT_TARGETS = {
    "download-session-button": "session",
    "download-color-mapping-button": "colors",
    "download-custom-groups-button": "groups",
}
_APPLY_INPUTS = (
    ("feature-selection-dropdown", "value"),
    ("loc-id-dropdown", "value"),
    ("pmap-neighbors", "value"),
    ("date-filter-start-picker", "date"),
    ("date-filter-end-picker", "date"),
)


def _pending_status(sid: str, current: ApplyInputs) -> PendingStatus:
    """Compare `current` with what `sid`'s results were calculated from.
    Raises StateMissing if the session has no dataset."""
    store = _store()
    session_doc = store.get_session(sid)
    return pending_changes(
        store.get_applied(sid),
        current,
        dataset_hash(store.get_bytes(sid, "df")),
        _get_date_filter_bounds(sid, session_doc),
    )


def _export_requests(target: str) -> list:
    """Values for the three request stores: a fresh one for `target` only."""
    return [
        uuid.uuid4().hex if name == target else dash.no_update
        for name in _EXPORT_TARGETS.values()
    ]


@app.callback(
    Output("apply-button", "style"),
    Output("apply-button", "title"),
    [Input(*component) for component in _APPLY_INPUTS],
    Input("session", "data"),
    Input("working-data", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.pending", fallback=(BUTTON_STYLE, ""))
def highlight_apply_button(
    analytes: Optional[List[str]],
    locations: Optional[List[str]],
    n_neighbors: Optional[int],
    date_start: Optional[str],
    date_end: Optional[str],
    session: Optional[dict],
    working_data: Optional[dict],
) -> Tuple[dict, str]:
    """Colour Apply while the results don't reflect the screen."""
    sid = _sid_of(session)
    if sid is None:
        return BUTTON_STYLE, ""
    current = ApplyInputs.from_values(analytes, locations, n_neighbors, date_start, date_end)
    try:
        status = _pending_status(sid, current)
    except StateMissing:
        return BUTTON_STYLE, ""
    if not status.calculated:
        return APPLY_PENDING_STYLE, "Not calculated yet"
    if status.pending:
        return APPLY_PENDING_STYLE, f"Not applied: {', '.join(status.changes)}"
    return BUTTON_STYLE, ""


@app.callback(
    Output("export-pending-modal", "is_open"),
    Output("export-pending-target", "data"),
    Output("export-pending-message", "children"),
    Output("export-apply-button", "children"),
    Output("export-drop-button", "style"),
    Output("export-skip-button", "style"),
    Output("export-session-request", "data"),
    Output("export-colors-request", "data"),
    Output("export-groups-request", "data"),
    Output("global-alert-container", "children", allow_duplicate=True),
    [Input(button, "n_clicks") for button in _EXPORT_TARGETS],
    State("session", "data"),
    [State(*component) for component in _APPLY_INPUTS],
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.export", fallback=(dash.no_update,) * 10)
def request_export(
    session_clicks: Optional[int],
    colors_clicks: Optional[int],
    groups_clicks: Optional[int],
    session: Optional[dict],
    analytes: Optional[List[str]],
    locations: Optional[List[str]],
    n_neighbors: Optional[int],
    date_start: Optional[str],
    date_end: Optional[str],
) -> tuple:
    """Pass a download request straight through, or open the popup first if the
    results are out of date."""
    target = _EXPORT_TARGETS[ctx.triggered_id]
    no_modal = (False, None, *(dash.no_update,) * 4)
    sid = _sid_of(session)
    if sid is None:
        return (*no_modal, *_export_requests(target), dash.no_update)
    current = ApplyInputs.from_values(analytes, locations, n_neighbors, date_start, date_end)
    try:
        status = _pending_status(sid, current)
        nothing_to_export = target == "groups" and not _store().get_session(sid)["meta_data"].get(
            "custom_group_columns"
        )
    except StateMissing:
        return (*no_modal, *(dash.no_update,) * 3, _expired_alert())
    if not status.pending or nothing_to_export:
        return (*no_modal, *_export_requests(target), dash.no_update)

    changed = bool(status.changed_inputs)
    hidden = {"display": "none"}
    return (
        True,
        target,
        f"The results don't reflect these changes: {', '.join(status.changes)}.",
        "Apply changes and download" if changed else "Apply and download",
        BUTTON_STYLE if changed else hidden,
        hidden if changed else BUTTON_STYLE,
        *(dash.no_update,) * 3,
        dash.no_update,
    )


@app.callback(
    Output("export-pending-modal", "is_open", allow_duplicate=True),
    Output("export-session-request", "data", allow_duplicate=True),
    Output("export-colors-request", "data", allow_duplicate=True),
    Output("export-groups-request", "data", allow_duplicate=True),
    Output("working-data", "data", allow_duplicate=True),
    Output("session", "data", allow_duplicate=True),
    Output("global-alert-container", "children", allow_duplicate=True),
    [Output(*component, allow_duplicate=True) for component in _APPLY_INPUTS],
    Input("export-drop-button", "n_clicks"),
    Input("export-apply-button", "n_clicks"),
    Input("export-skip-button", "n_clicks"),
    Input("export-cancel-button", "n_clicks"),
    State("export-pending-target", "data"),
    State("session", "data"),
    [State(*component) for component in _APPLY_INPUTS],
    State("map-group-dropdown", "value"),
    State("plot-group-dropdown-1", "value"),
    State("plot-group-dropdown-2", "value"),
    prevent_initial_call=True,
)
@log_and_surface_error("app.callbacks.export", error_output_index=6, fallback=(dash.no_update,) * 11)
def resolve_export(
    drop_clicks: Optional[int],
    apply_clicks: Optional[int],
    skip_clicks: Optional[int],
    cancel_clicks: Optional[int],
    target: Optional[str],
    session: Optional[dict],
    analytes: Optional[List[str]],
    locations: Optional[List[str]],
    n_neighbors: Optional[int],
    date_start: Optional[str],
    date_end: Optional[str],
    map_group: Optional[str],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
) -> tuple:
    """Act on the popup's choice, then request the download it was guarding."""
    choice = ctx.triggered_id
    sid = _sid_of(session)
    keep = (dash.no_update,) * 3
    keep_inputs = (dash.no_update,) * len(_APPLY_INPUTS)
    if choice == "export-cancel-button" or sid is None or target is None:
        return (False, *keep, dash.no_update, dash.no_update, dash.no_update, *keep_inputs)

    working_token = session_token = dash.no_update
    inputs = keep_inputs
    if choice == "export-apply-button":
        working_token, session_token, alert = process_working_data(
            apply_clicks,
            session,
            analytes,
            locations,
            n_neighbors,
            map_group,
            plot_group_1,
            plot_group_2,
            date_start,
            date_end,
        )
        if working_token is None:
            if alert is dash.no_update:
                alert = dbc.Alert(
                    "Apply failed, so nothing was downloaded. Check the analytes, locations "
                    "and number of neighbors.",
                    color="danger",
                    dismissable=True,
                )
            return (False, *keep, dash.no_update, dash.no_update, alert, *keep_inputs)
    elif choice == "export-drop-button":
        try:
            store = _store()
            applied = store.get_applied(sid)
            bounds = _get_date_filter_bounds(sid, store.get_session(sid))
        except StateMissing:
            return (False, *keep, dash.no_update, dash.no_update, _expired_alert(), *keep_inputs)
        if applied is not None:
            inputs = (
                applied["analytes"],
                applied["locations"],
                applied["n_neighbors"],
                *(applied["date_range"] or bounds or (None, None)),
            )
    return (
        False,
        *_export_requests(target),
        working_token,
        session_token,
        dash.no_update,
        *inputs,
    )


# plotting callbacks
# One per biplot, so a PCA axis change doesn't rebuild PaCMAP. Separate callbacks
# rather than `no_update`: Dash drops a superseded request's response, which could
# leave the untouched plot stale.
_BIPLOT_INPUTS = (
    Input("working-data", "data"),
    Input("map", "selectedData"),
    Input("plot-group-dropdown-1", "value"),
    Input("plot-group-dropdown-2", "value"),
    Input("date-range-slider", "value"),
    Input("custom-color-overrides", "data"),
)
_PCA_AXIS_IDS = {"pca-x-component", "pca-y-component"}


def _build_data_plotter(
    working_data: Optional[dict],
    selectedData: Optional[dict],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
    date_range: Optional[List[int]],
    custom_color_overrides: Optional[str],
    meta_data: Optional[Any],
) -> Tuple[Optional[DataPlotter], Any]:
    """`(plotter, alert)` for the current working data/selection; the plotter
    is None when there is nothing to plot."""
    sid = _sid_of(working_data)
    if sid is None or meta_data is None:
        return None, dash.no_update

    try:
        frames = _store().get_working(sid)
        meta_data = _resolve_meta(meta_data)
    except StateMissing:
        logger.warning("Plot requested for expired session %s", sid)
        return None, _expired_alert()

    overrides = load_store(custom_color_overrides) or {}
    if overrides:
        meta_data["dict_generic_colors"] = merge_color_overrides(
            meta_data["dict_generic_colors"], overrides
        )

    data_plotter = DataPlotter(
        frames,
        meta_data,
        selectedData,
        [plot_group_1, plot_group_2],
        date_range,
    )
    return data_plotter, dash.no_update


@app.callback(
    Output("pca-plot", "figure"),
    Output("global-alert-container", "children", allow_duplicate=True),
    [*_BIPLOT_INPUTS, Input("pca-x-component", "value"), Input("pca-y-component", "value")],
    State("meta-data", "data"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.plotting", fallback=(empty_fig(), dash.no_update))
def plot_pca_biplot(
    working_data: Optional[dict],
    selectedData: Optional[dict],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
    date_range: Optional[List[int]],
    custom_color_overrides: Optional[str],
    pca_x_component: Optional[str],
    pca_y_component: Optional[str],
    meta_data: Optional[Any],
) -> Tuple[Any, Any]:
    """Rebuild the PCA biplot."""
    data_plotter, alert = _build_data_plotter(
        working_data,
        selectedData,
        plot_group_1,
        plot_group_2,
        date_range,
        custom_color_overrides,
        meta_data,
    )
    if data_plotter is None:
        return empty_fig(), alert
    fig = data_plotter.plot_pca(x_col=pca_x_component or "PC1", y_col=pca_y_component or "PC2")
    return fig, alert


@app.callback(
    Output("pmap-plot", "figure"),
    Output("global-alert-container", "children", allow_duplicate=True),
    list(_BIPLOT_INPUTS),
    State("meta-data", "data"),
    State("pmap-neighbors", "value"),
    prevent_initial_call=True,
)
@log_and_prevent_update("app.callbacks.plotting", fallback=(empty_fig(), dash.no_update))
def plot_pmap_biplot(
    working_data: Optional[dict],
    selectedData: Optional[dict],
    plot_group_1: Optional[str],
    plot_group_2: Optional[str],
    date_range: Optional[List[int]],
    custom_color_overrides: Optional[str],
    meta_data: Optional[Any],
    n_neighbors: Optional[int],
) -> Tuple[Any, Any]:
    """Rebuild the PaCMAP biplot."""
    data_plotter, alert = _build_data_plotter(
        working_data,
        selectedData,
        plot_group_1,
        plot_group_2,
        date_range,
        custom_color_overrides,
        meta_data,
    )
    if data_plotter is None:
        return empty_fig(), alert
    return data_plotter.plot_pmap(n_neighbors=n_neighbors), alert


# TURN OFF FOR DEPLOYMENT WITH GUNICORN
port = 8050
if __name__ == "__main__":
    app.run(debug=False, port=port)
    # app.run(debug=True, port=port)
