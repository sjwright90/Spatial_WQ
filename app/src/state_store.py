"""Server-side (Redis) state for the Dash app.

Replaces round-tripping the whole dataset through ``dcc.Store`` JSON blobs.
Browser stores hold only small tokens (``{"sid", "ver"}``); the data lives in
Redis under ``wq:{sid}:<name>`` with a sliding TTL.

Keys per ``sid``:
    raw       uploaded CSV text, staged between the two upload steps (short TTL)
    df        df_master, parquet
    meta      session doc (meta_data, plotting_data, custom_color_overrides, ...), JSON
    dr:pca    PCA scores frame, parquet
    dr:pmap   PaCMAP frame, parquet
    dr:ldg    PCA loadings frame, parquet
    dr:info   explained-variance list and fit settings, JSON
    provenance    history of upload/apply/custom-group events, JSON (see provenance.py)
    clustering    last KMeans run, held until the custom group is finalized or cancelled
    applied       inputs and dataset hash the working data was calculated from, JSON

Shared by all sids: ``wq:cache:{hash}:dr:*`` (whole PCA/PaCMAP results) and
``wq:pmapcache:{hash}`` (PaCMAP coordinates, keyed on the numeric input only).

Saved sessions are Redis-side ``COPY``s of ``df`` + ``meta`` + ``provenance`` to
``session:{user_id}:{name}:df|meta|provenance`` (working data is deliberately excluded and
recomputed on Apply). A downloadable bundle is a zip of ``df.parquet`` +
``meta.json`` + ``provenance.json``.

Uses its own *binary* client - ``session_manager``'s pool is
``decode_responses=True``, which corrupts parquet bytes.
"""

import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import redis

from .logging_config import get_logger
from .provenance import (
    ProvenanceEvent,
    dataset_hash,
    environment_info,
    format_json,
    library_versions,
    new_history,
)

logger = get_logger(__name__)

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
STATE_DB = int(os.getenv("WQ_STATE_DB", 1))  # working state (wq:*)
PERSIST_DB = int(os.getenv("WQ_PERSIST_DB", 0))  # saved snapshots (session:*)

STATE_TTL_SECONDS = int(os.getenv("WQ_STATE_TTL", 24 * 3600))
RAW_TTL_SECONDS = 15 * 60
SNAPSHOT_TTL_SECONDS = 7 * 24 * 3600

_DR_NAMES = ("dr:pca", "dr:pmap", "dr:ldg", "dr:info")
_SNAPSHOT_PARTS = ("df", "meta")
_PROVENANCE = "provenance"  # optional in snapshots/bundles: older ones lack it
_CLUSTERING = "clustering"
_APPLIED = "applied"
# Bump when the PCA/PaCMAP pipeline changes, so older cached results stop matching
REDUCTION_CACHE_VERSION = 3
BUNDLE_DF_NAME = "df.parquet"
BUNDLE_META_NAME = "meta.json"
BUNDLE_PROVENANCE_NAME = "provenance.json"


class StateMissing(KeyError):
    """A server-side state key is absent (expired, evicted or never written)."""


def _to_parquet_bytes(df: pd.DataFrame) -> bytes:
    """Serialize `df` to parquet bytes, coercing column names to str and, if
    pyarrow rejects mixed-type object columns, those columns to str."""
    if not all(isinstance(c, str) for c in df.columns):
        df = df.copy()
        df.columns = [str(c) for c in df.columns]
    buf = io.BytesIO()
    try:
        df.to_parquet(buf, engine="pyarrow")
    except (TypeError, ValueError):  # pyarrow ArrowTypeError/ArrowInvalid subclass these
        df = df.copy()
        for col in df.columns[df.dtypes == object]:
            df[col] = df[col].astype(str)
        buf = io.BytesIO()
        df.to_parquet(buf, engine="pyarrow")
    return buf.getvalue()


def _from_parquet_bytes(data: bytes, columns: Optional[List[str]] = None) -> pd.DataFrame:
    return pd.read_parquet(io.BytesIO(data), engine="pyarrow", columns=columns)


def reduction_cache_key(df_bytes: bytes, params: Dict[str, Any]) -> str:
    """Content hash of everything a PCA/PaCMAP result depends on: the stored
    dataset, the Apply `params`, library versions and the cache version."""
    meta = {
        "cache_version": REDUCTION_CACHE_VERSION,
        "libs": library_versions(),
        "params": params,
    }
    digest = hashlib.sha256(df_bytes)
    digest.update(json.dumps(meta, sort_keys=True, default=str).encode("utf-8"))
    return digest.hexdigest()


class StateStore:
    """Thin typed wrapper around a binary Redis client. See module docstring."""

    def __init__(
        self,
        client: Optional[Any] = None,
        persist_client: Optional[Any] = None,
        ttl: int = STATE_TTL_SECONDS,
    ) -> None:
        self.r = client or redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=STATE_DB)
        self.r_persist = persist_client or (
            self.r
            if client is not None and STATE_DB == PERSIST_DB
            else redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=PERSIST_DB)
        )
        self.ttl = ttl

    # ---- keys / tokens ---------------------------------------------------
    @staticmethod
    def key(sid: str, name: str) -> str:
        return f"wq:{sid}:{name}"

    @staticmethod
    def new_token(sid: str) -> Dict[str, str]:
        """Fresh `{sid, ver}` token. A new `ver` on every write is what makes
        the store change and re-fire every callback that Inputs on it."""
        return {"sid": sid, "ver": uuid.uuid4().hex[:12]}

    @staticmethod
    def new_sid() -> str:
        return uuid.uuid4().hex

    # ---- bytes -----------------------------------------------------------
    def put_bytes(self, sid: str, name: str, data: bytes, ttl: Optional[int] = None) -> None:
        self.r.set(self.key(sid, name), data, ex=ttl or self.ttl)

    def get_bytes(self, sid: str, name: str) -> bytes:
        """Fetch a value and slide its TTL. Raises StateMissing if absent."""
        k = self.key(sid, name)
        data = self.r.get(k)
        if data is None:
            raise StateMissing(f"'{name}' is missing for this session (expired or evicted)")
        self.r.expire(k, self.ttl)
        return data

    def exists(self, sid: str, name: str) -> bool:
        return bool(self.r.exists(self.key(sid, name)))

    def delete(self, sid: str, *names: str) -> None:
        if names:
            self.r.delete(*(self.key(sid, n) for n in names))

    # ---- json ------------------------------------------------------------
    def put_json(self, sid: str, name: str, obj: Any, ttl: Optional[int] = None) -> None:
        self.put_bytes(sid, name, json.dumps(obj).encode("utf-8"), ttl)

    def get_json(self, sid: str, name: str) -> Any:
        return json.loads(self.get_bytes(sid, name))

    # ---- dataframes ------------------------------------------------------
    def put_df(
        self, sid: str, name: str, df: pd.DataFrame, col_datetime: Optional[str] = None
    ) -> None:
        """Store `df` as parquet. `col_datetime` is truncated to the day, which
        matches the "%Y-%m-%d" round trip `pandas_to_json` used to apply."""
        if col_datetime:
            df = df.copy()
            df[col_datetime] = pd.to_datetime(df[col_datetime]).dt.normalize()
        self.put_bytes(sid, name, _to_parquet_bytes(df))

    def get_df(self, sid: str, name: str, columns: Optional[List[str]] = None) -> pd.DataFrame:
        """Load a stored frame; `columns` prunes the parquet read."""
        return _from_parquet_bytes(self.get_bytes(sid, name), columns)

    # ---- session doc / master df ----------------------------------------
    def put_session(self, sid: str, doc: Dict[str, Any]) -> None:
        self.put_json(sid, "meta", doc)

    def get_session(self, sid: str) -> Dict[str, Any]:
        """Session doc. Also slides the TTL of every key for `sid`, so df/dr
        can't expire while meta (read far more often) stays alive."""
        doc = self.get_json(sid, "meta")
        self.touch(sid)
        return doc

    def touch(self, sid: str) -> None:
        pipe = self.r.pipeline()
        for name in ("df", _PROVENANCE, _CLUSTERING, _APPLIED, *_DR_NAMES):
            pipe.expire(self.key(sid, name), self.ttl)
        pipe.execute()

    def get_df_master(self, sid: str, columns: Optional[List[str]] = None) -> pd.DataFrame:
        return self.get_df(sid, "df", columns)

    def put_df_master(self, sid: str, df: pd.DataFrame, col_datetime: Optional[str]) -> None:
        self.put_df(sid, "df", df, col_datetime)

    # ---- working (dimension-reduction) data -----------------------------
    def put_working(
        self,
        sid: str,
        df_plot_pca: pd.DataFrame,
        ldg_df: pd.DataFrame,
        expl_var: List[float],
        df_plot_pmap: pd.DataFrame,
        col_datetime: Optional[str],
        fit_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.put_df(sid, "dr:pca", df_plot_pca, col_datetime)
        self.put_df(sid, "dr:pmap", df_plot_pmap, col_datetime)
        self.put_df(sid, "dr:ldg", ldg_df)
        info = {"expl_var": list(map(float, expl_var)), "fit_info": fit_info or {}}
        self.put_json(sid, "dr:info", info)

    def get_fit_info(self, sid: str) -> Dict[str, Any]:
        """Fit settings of the current working data (cached along with it)."""
        return self.get_json(sid, "dr:info").get("fit_info", {})

    def get_working(self, sid: str) -> Dict[str, Any]:
        """`{df_plot_pca, ldg_df, expl_var, df_plot_pmap}`, the frame-valued
        shape `DataPlotter` accepts in place of the legacy JSON payload."""
        return {
            "df_plot_pca": self.get_df(sid, "dr:pca"),
            "ldg_df": self.get_df(sid, "dr:ldg"),
            "expl_var": self.get_json(sid, "dr:info")["expl_var"],
            "df_plot_pmap": self.get_df(sid, "dr:pmap"),
        }

    def clear_working(self, sid: str) -> None:
        self.delete(sid, *_DR_NAMES, _CLUSTERING, _APPLIED)

    def put_applied(self, sid: str, record: Dict[str, Any]) -> None:
        self.put_json(sid, _APPLIED, record)

    def get_applied(self, sid: str) -> Optional[Dict[str, Any]]:
        """None until Apply has run for the current dataset upload or load."""
        return self.get_json(sid, _APPLIED) if self.exists(sid, _APPLIED) else None

    # ---- provenance ------------------------------------------------------
    def get_provenance(self, sid: str) -> Dict[str, Any]:
        """`{schema_version, events}`; empty if nothing has been recorded."""
        if not self.exists(sid, _PROVENANCE):
            return new_history()
        return self.get_json(sid, _PROVENANCE)

    def append_provenance(self, sid: str, event_type: str, details: Dict[str, Any]) -> None:
        """Add an event, stamped with the time, environment and current dataset hash."""
        event = ProvenanceEvent(
            type=event_type,
            environment={**environment_info(), "pipeline_version": REDUCTION_CACHE_VERSION},
            dataset_sha256=dataset_hash(self.get_bytes(sid, "df")),
            details=details,
        )
        history = self.get_provenance(sid)
        history["events"].append(event.to_dict())
        self.put_json(sid, _PROVENANCE, history)
        logger.info("Recorded provenance event '%s'", event_type)

    def clear_provenance(self, sid: str) -> None:
        self.delete(sid, _PROVENANCE)

    # ---- pending KMeans run ----------------------------------------------
    def put_clustering(self, sid: str, record: Dict[str, Any]) -> None:
        self.put_json(sid, _CLUSTERING, record)

    def get_clustering(self, sid: str) -> Optional[Dict[str, Any]]:
        return self.get_json(sid, _CLUSTERING) if self.exists(sid, _CLUSTERING) else None

    def clear_clustering(self, sid: str) -> None:
        self.delete(sid, _CLUSTERING)

    # ---- dimension-reduction cache (content-addressed, shared by all sids)
    @staticmethod
    def _cache_key(digest: str, name: str) -> str:
        return f"wq:cache:{digest}:{name}"

    def save_reduction(self, sid: str, digest: str) -> None:
        """Copy `sid`'s working data into the cache entry `digest`."""
        for name in _DR_NAMES:
            self.r.set(self._cache_key(digest, name), self.get_bytes(sid, name), ex=self.ttl)

    def restore_reduction(self, sid: str, digest: str) -> bool:
        """Copy cache entry `digest` into `sid`'s working data. False, writing
        nothing, unless every part is still there."""
        keys = [self._cache_key(digest, name) for name in _DR_NAMES]
        values = [self.r.get(k) for k in keys]
        if any(v is None for v in values):
            return False
        for name, key, value in zip(_DR_NAMES, keys, values):
            self.put_bytes(sid, name, value)
            self.r.expire(key, self.ttl)
        return True

    # ---- PaCMAP cache (keyed on the numeric input, shared by all sids) ---
    @staticmethod
    def _embedding_key(matrix: np.ndarray, analytes: List[str], n_neighbors: int) -> str:
        meta = {
            "cache_version": REDUCTION_CACHE_VERSION,
            "libs": library_versions(),
            "analytes": list(analytes),
            "n_neighbors": n_neighbors,
            "shape": matrix.shape,
            "dtype": matrix.dtype.str,
        }
        digest = hashlib.sha256(json.dumps(meta, sort_keys=True, default=str).encode("utf-8"))
        digest.update(np.ascontiguousarray(matrix).tobytes())
        return f"wq:pmapcache:{digest.hexdigest()}"

    def load_embedding(
        self, matrix: np.ndarray, analytes: List[str], n_neighbors: int
    ) -> Optional[Tuple[np.ndarray, Dict[str, Any]]]:
        """`(coords, fit settings)` previously computed from this exact input, else None."""
        key = self._embedding_key(matrix, analytes, n_neighbors)
        data = self.r.get(key)
        if data is None:
            return None
        self.r.expire(key, self.ttl)
        with np.load(io.BytesIO(data), allow_pickle=False) as npz:
            return npz["coords"], json.loads(str(npz["fit"]))

    def save_embedding(
        self,
        matrix: np.ndarray,
        analytes: List[str],
        n_neighbors: int,
        coords: np.ndarray,
        fit: Dict[str, Any],
    ) -> None:
        buf = io.BytesIO()
        np.savez(buf, coords=coords, fit=np.array(json.dumps(fit)))
        key = self._embedding_key(matrix, analytes, n_neighbors)
        self.r.set(key, buf.getvalue(), ex=self.ttl)

    # ---- Redis-side saved sessions (COPY) --------------------------------
    @staticmethod
    def _snap_key(user_id: str, name: str, part: str) -> str:
        return f"session:{user_id}:{name}:{part}"

    def save_snapshot(self, sid: str, user_id: str, name: str) -> None:
        """COPY this sid's df, meta and provenance to persistent keys (1-week TTL)."""
        for part in _SNAPSHOT_PARTS:
            if not self.r.exists(self.key(sid, part)):
                raise StateMissing(f"'{part}' is missing for this session - nothing to save")
        for part in _SNAPSHOT_PARTS:
            src, dst = self.key(sid, part), self._snap_key(user_id, name, part)
            self.r.copy(src, dst, destination_db=PERSIST_DB, replace=True)
            self.r_persist.expire(dst, SNAPSHOT_TTL_SECONDS)
        dst = self._snap_key(user_id, name, _PROVENANCE)
        if self.exists(sid, _PROVENANCE):
            src = self.key(sid, _PROVENANCE)
            self.r.copy(src, dst, destination_db=PERSIST_DB, replace=True)
            self.r_persist.expire(dst, SNAPSHOT_TTL_SECONDS)
        else:
            self.r_persist.delete(dst)

    def list_snapshots(self, user_id: str) -> List[str]:
        prefix, suffix = f"session:{user_id}:", ":meta"
        escaped = re.sub(r"([\[\]*?\\])", r"\\\1", user_id)
        pattern = f"session:{escaped}:*:meta"
        names = []
        for k in self.r_persist.scan_iter(match=pattern):
            k = k.decode("utf-8") if isinstance(k, bytes) else k
            names.append(k[len(prefix) : -len(suffix)])
        return sorted(names)

    def load_snapshot(self, sid: str, user_id: str, name: str) -> bool:
        """COPY a saved session into `sid`'s working keys. False if not found.
        Working data is cleared - the user re-Applies to recompute it."""
        for part in _SNAPSHOT_PARTS:
            if not self.r_persist.exists(self._snap_key(user_id, name, part)):
                return False
        for part in _SNAPSHOT_PARTS:
            src, dst = self._snap_key(user_id, name, part), self.key(sid, part)
            self.r_persist.copy(src, dst, destination_db=STATE_DB, replace=True)
            self.r.expire(dst, self.ttl)
        self.clear_provenance(sid)
        src = self._snap_key(user_id, name, _PROVENANCE)
        if self.r_persist.exists(src):
            dst = self.key(sid, _PROVENANCE)
            self.r_persist.copy(src, dst, destination_db=STATE_DB, replace=True)
            self.r.expire(dst, self.ttl)
        self.clear_working(sid)
        return True

    # ---- downloadable bundle (zip) ---------------------------------------
    def export_bundle(self, sid: str) -> bytes:
        """Zip of df.parquet, meta.json and provenance.json (no working data)."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:  # parquet is already compressed
            zf.writestr(BUNDLE_DF_NAME, self.get_bytes(sid, "df"))
            zf.writestr(BUNDLE_META_NAME, self.get_bytes(sid, "meta"))
            history = format_json(self.get_provenance(sid))
            zf.writestr(BUNDLE_PROVENANCE_NAME, history)
        return buf.getvalue()

    def import_bundle(self, sid: str, data: bytes) -> None:
        """Unpack an export_bundle zip into `sid`'s working keys. Validates
        the members parse before writing anything."""
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            if not {BUNDLE_DF_NAME, BUNDLE_META_NAME} <= names:
                raise ValueError(f"Bundle must contain {BUNDLE_DF_NAME} and {BUNDLE_META_NAME}")
            df_bytes = zf.read(BUNDLE_DF_NAME)
            meta_bytes = zf.read(BUNDLE_META_NAME)
            history = (
                json.loads(zf.read(BUNDLE_PROVENANCE_NAME))
                if BUNDLE_PROVENANCE_NAME in names
                else None
            )
        if history is not None and not (
            isinstance(history, dict) and isinstance(history.get("events"), list)
        ):
            raise ValueError(f"{BUNDLE_PROVENANCE_NAME} is not a valid history")
        _from_parquet_bytes(df_bytes)
        doc = json.loads(meta_bytes)
        if "meta_data" not in doc or "plotting_data" not in doc:
            raise ValueError(f"{BUNDLE_META_NAME} is not a valid session document")
        self.put_bytes(sid, "df", df_bytes)
        self.put_bytes(sid, "meta", meta_bytes)
        self.clear_provenance(sid)
        if history is not None:
            self.put_json(sid, _PROVENANCE, history)
        self.clear_working(sid)


_store: Optional[StateStore] = None


def get_state_store() -> StateStore:
    """Process-wide lazily-created StateStore (redis-py clients connect lazily)."""
    global _store
    if _store is None:
        _store = StateStore()
    return _store
