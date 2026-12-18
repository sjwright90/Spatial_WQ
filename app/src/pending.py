"""Compare the Apply inputs on screen with the ones the current results were
calculated from."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ApplyInputs:
    """The values Apply computes PCA/PaCMAP from."""

    analytes: List[str]
    locations: List[Any]
    n_neighbors: Optional[int]
    date_range: Optional[List[str]]

    @classmethod
    def from_values(
        cls,
        analytes: Optional[List[str]],
        locations: Optional[List[Any]],
        n_neighbors: Optional[int],
        date_start: Optional[str],
        date_end: Optional[str],
    ) -> "ApplyInputs":
        """Build from the raw component values; a date filter needs both ends."""
        date_range = [date_start, date_end] if date_start and date_end else None
        return cls(list(analytes or []), list(locations or []), n_neighbors, date_range)


@dataclass
class PendingStatus:
    """How the screen differs from the calculated results."""

    calculated: bool
    changed_inputs: List[str] = field(default_factory=list)
    dataset_changed: bool = False

    @property
    def pending(self) -> bool:
        """Results exist but are out of date."""
        return self.calculated and bool(self.changed_inputs or self.dataset_changed)

    @property
    def changes(self) -> List[str]:
        """Human-readable names of everything not yet applied."""
        dataset = ["new custom group"] if self.dataset_changed else []
        return self.changed_inputs + dataset


def pending_changes(
    applied: Optional[Dict[str, Any]],
    current: ApplyInputs,
    dataset_sha256: str,
    date_bounds: Optional[List[str]] = None,
) -> PendingStatus:
    """Status of `current` against the `applied` record (None if never calculated).

    Analyte and location order are ignored. A missing date range means no filter,
    so it equals `date_bounds`, the data's full range.
    """
    if applied is None:
        return PendingStatus(calculated=False)
    comparisons = {
        "analytes": sorted(map(str, current.analytes)) != sorted(map(str, applied["analytes"])),
        "locations": sorted(map(str, current.locations)) != sorted(map(str, applied["locations"])),
        "number of neighbors": current.n_neighbors != applied["n_neighbors"],
        "date filter": (current.date_range or date_bounds)
        != (applied["date_range"] or date_bounds),
    }
    return PendingStatus(
        calculated=True,
        changed_inputs=[name for name, changed in comparisons.items() if changed],
        dataset_changed=dataset_sha256 != applied["dataset_sha256"],
    )
