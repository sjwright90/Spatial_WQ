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
    "voyager",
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


def new_history() -> Dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "events": []}


def category_methods(
    draft: Dict[str, List[str]], clusters: Optional[Dict[str, List[str]]]
) -> Dict[str, str]:
    """How each draft category was made, given the last KMeans assignments:
    same members as a cluster (renamed or not), a cluster name with changed
    members, or manual."""
    clusters = clusters or {}
    cluster_sets = [set(ids) for ids in clusters.values()]
    methods = {}
    for name, ids in draft.items():
        if set(ids) in cluster_sets:
            methods[name] = METHOD_KMEANS
        elif name in clusters:
            methods[name] = METHOD_KMEANS_EDITED
        else:
            methods[name] = METHOD_MANUAL
    return methods
