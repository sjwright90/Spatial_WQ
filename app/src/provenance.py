"""Provenance records: what produced a session's results.

Documentation only - nothing here is read back to recompute a result. Events
are stored by `StateStore.append_provenance` and exported as `provenance.json`
in the session zip.
"""

import hashlib
import json
import platform
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1
LIBS = (
    "numpy",
    "pandas",
    "scikit-learn",
    "pacmap",
    "numba",
    "scipy",
    "faiss-cpu",  # pacmap>=0.9 neighbor search
    "voyager",  # pacmap 0.8 neighbor search
    "llvmlite",
    "pyarrow",
)

METHOD_KMEANS = "kmeans"
METHOD_KMEANS_EDITED = "kmeans_edited"
METHOD_MANUAL = "manual"


def _library_version(name: str) -> Optional[str]:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


@lru_cache(maxsize=None)
def _installed_versions() -> tuple:
    # Looked up once per process: the lookup is slow and can't change while running
    return tuple((lib, _library_version(lib)) for lib in LIBS)


def library_versions() -> Dict[str, Optional[str]]:
    """Installed version of each library in `LIBS`, None if absent."""
    return dict(_installed_versions())


def environment_info() -> Dict[str, Any]:
    """Python, OS, architecture and library versions of this process."""
    return {
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "architecture": platform.machine(),
        "libs": library_versions(),
    }


def dataset_hash(df_bytes: bytes) -> str:
    """SHA-256 of the stored parquet, i.e. of `df.parquet` in the session zip."""
    return hashlib.sha256(df_bytes).hexdigest()


def jsonable(value: Any) -> Any:
    """`value` as plain JSON types; anything unserializable becomes its str."""
    return json.loads(json.dumps(value, default=str))


@dataclass
class ProvenanceEvent:
    """One entry of the history: `upload`, `apply` or `custom_group`."""

    type: str
    environment: Dict[str, Any]
    dataset_sha256: str
    details: Dict[str, Any] = field(default_factory=dict)
    time_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        details = out.pop("details")
        return jsonable({**out, **details})


def format_json(value: Any, depth: int = 0) -> str:
    """Indented JSON, but with each list of plain values kept on one line."""
    if isinstance(value, dict) and value:
        items = [f"{json.dumps(k)}: {format_json(v, depth + 1)}" for k, v in value.items()]
        brackets = "{}"
    elif isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
        items = [format_json(v, depth + 1) for v in value]
        brackets = "[]"
    else:
        return json.dumps(value)
    pad = "  " * (depth + 1)
    body = ",\n".join(pad + item for item in items)
    return f"{brackets[0]}\n{body}\n{'  ' * depth}{brackets[1]}"


def new_history() -> Dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "events": []}


def describe_categories(
    draft: Dict[str, List[str]], clusters: Optional[Dict[str, List[str]]]
) -> List[Dict[str, Any]]:
    """`{name, method, cluster, members}` per draft category, given the last
    KMeans assignments. `method` is kmeans (same members as a cluster, renamed
    or not), kmeans_edited (cluster name kept, members changed) or manual;
    `cluster` names the KMeans cluster it came from."""
    clusters = clusters or {}
    out = []
    for name, ids in draft.items():
        match = next((c for c, members in clusters.items() if set(members) == set(ids)), None)
        if match is not None:
            method, cluster = METHOD_KMEANS, match
        elif name in clusters:
            method, cluster = METHOD_KMEANS_EDITED, name
        else:
            method, cluster = METHOD_MANUAL, None
        out.append({"name": name, "method": method, "cluster": cluster, "members": ids})
    return out


def summarize_kmeans_run(run: Dict[str, Any], categories: List[Dict[str, Any]]) -> Dict[str, Any]:
    """`run` with member lists only for clusters no category reproduces exactly,
    so IDs already listed under a category aren't repeated."""
    kept = {c["cluster"] for c in categories if c["method"] == METHOD_KMEANS}
    out = {k: v for k, v in run.items() if k != "assignments"}
    out["cluster_sizes"] = {name: len(ids) for name, ids in run["assignments"].items()}
    out["changed_or_unused_clusters"] = {
        name: ids for name, ids in run["assignments"].items() if name not in kept
    }
    return out
