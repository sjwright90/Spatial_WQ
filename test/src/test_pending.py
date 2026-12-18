import unittest

from app.src.pending import ApplyInputs, pending_changes

APPLIED = {
    "analytes": ["Zn", "Cu"],
    "locations": ["S0", "S1"],
    "n_neighbors": 15,
    "date_range": ["2020-01-01", "2020-12-01"],
    "dataset_sha256": "abc",
}
BOUNDS = ["2020-01-01", "2020-12-01"]


def _current(**changes) -> ApplyInputs:
    values = {k: v for k, v in APPLIED.items() if k != "dataset_sha256"}
    return ApplyInputs(**{**values, **changes})


class TestPendingChanges(unittest.TestCase):
    def test_never_calculated_is_not_pending(self):
        status = pending_changes(None, _current(), "abc")
        self.assertFalse(status.calculated)
        self.assertFalse(status.pending)

    def test_order_is_ignored(self):
        current = _current(analytes=["Cu", "Zn"], locations=["S1", "S0"])
        self.assertFalse(pending_changes(APPLIED, current, "abc").pending)

    def test_each_input_is_reported(self):
        for name, change in (
            ("analytes", {"analytes": ["Zn"]}),
            ("locations", {"locations": ["S0"]}),
            ("number of neighbors", {"n_neighbors": None}),
            ("date filter", {"date_range": ["2020-02-01", "2020-12-01"]}),
        ):
            with self.subTest(name):
                status = pending_changes(APPLIED, _current(**change), "abc", BOUNDS)
                self.assertEqual(status.changes, [name])
                self.assertTrue(status.pending)

    def test_missing_date_range_equals_full_range(self):
        applied = {**APPLIED, "date_range": None}
        self.assertFalse(pending_changes(applied, _current(), "abc", BOUNDS).pending)

    def test_dataset_change(self):
        status = pending_changes(APPLIED, _current(), "xyz")
        self.assertTrue(status.pending)
        self.assertEqual(status.changed_inputs, [])
        self.assertEqual(status.changes, ["new custom group"])

    def test_date_filter_needs_both_ends(self):
        inputs = ApplyInputs.from_values(["Zn"], ["S0"], 5, "2020-01-01", None)
        self.assertIsNone(inputs.date_range)


if __name__ == "__main__":
    unittest.main()
