import fnmatch
import io
import json
import re
import unittest
import zipfile
from typing import Dict, Optional

import pandas as pd

from app.src import state_store
from app.src.state_store import StateMissing, StateStore


class FakeRedis:
    """Minimal multi-DB, TTL-recording stand-in for a binary redis.Redis."""

    def __init__(self, server: Dict[int, dict], db: int) -> None:
        self.server, self.db = server, db
        self.server.setdefault(db, {})

    @property
    def data(self) -> dict:
        return self.server[self.db]

    def set(self, key, value, ex: Optional[int] = None):
        self.data[key] = [value, ex]

    def get(self, key):
        item = self.data.get(key)
        return item[0] if item else None

    def exists(self, key):
        return int(key in self.data)

    def expire(self, key, ttl):
        if key in self.data:
            self.data[key][1] = ttl
            return True
        return False

    def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    def copy(self, src, dst, destination_db=None, replace=False):
        if src not in self.data:
            return False
        dest = self.server.setdefault(self.db if destination_db is None else destination_db, {})
        if dst in dest and not replace:
            return False
        dest[dst] = list(self.data[src])
        return True

    def scan_iter(self, match="*"):
        # Redis glob treats "\x" as a literal x; fnmatch spells that "[x]".
        pattern = re.sub(r"\\(.)", lambda m: f"[{m.group(1)}]", match)
        return iter([k.encode() for k in list(self.data) if fnmatch.fnmatchcase(k, pattern)])

    def pipeline(self):
        outer = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def expire(self, key, ttl):
                self.ops.append((key, ttl))

            def execute(self):
                return [outer.expire(k, t) for k, t in self.ops]

        return _Pipe()


def make_store(ttl: int = 100, store_cls: type = StateStore) -> StateStore:
    """`store_cls` lets the app tests build the store from the same module
    object app.py imported (it imports `src.*`, not `app.src.*`), so
    `except StateMissing` in app.py matches what the store raises."""
    server: Dict[int, dict] = {}
    return store_cls(
        client=FakeRedis(server, state_store.STATE_DB),
        persist_client=FakeRedis(server, state_store.PERSIST_DB),
        ttl=ttl,
    )


def sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "LOC_ID": ["A", "B", "C"],
            "Sample_Date": pd.to_datetime(["2020-01-01", "2020-06-15 13:45", None], format="mixed"),
            "Zn": [1.123456789012345, 2.5, 3.0],
            "Group": ["x", "y", "x"],
        },
        index=[5, 7, 9],
    )


def session_doc() -> dict:
    return {"meta_data": {"cols_key_meta": {"date": "Sample_Date"}}, "plotting_data": {"a": 1}}


class TestStateStoreFrames(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.sid = "sid1"

    def test_df_round_trip_preserves_values_dtypes_and_index(self):
        df = sample_df()
        self.store.put_df(self.sid, "df", df, "Sample_Date")
        out = self.store.get_df(self.sid, "df")
        self.assertEqual(list(out.index), [5, 7, 9])
        self.assertEqual(out["Zn"].tolist(), df["Zn"].tolist())  # exact, no 15-digit JSON rounding
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(out["Sample_Date"]))

    def test_date_column_truncated_to_day_like_legacy_json_round_trip(self):
        self.store.put_df(self.sid, "df", sample_df(), "Sample_Date")
        out = self.store.get_df(self.sid, "df")
        self.assertEqual(out["Sample_Date"].iloc[1], pd.Timestamp("2020-06-15"))
        self.assertTrue(pd.isna(out["Sample_Date"].iloc[2]))

    def test_column_pruned_read(self):
        self.store.put_df(self.sid, "df", sample_df(), "Sample_Date")
        out = self.store.get_df_master(self.sid, columns=["Sample_Date"])
        self.assertEqual(list(out.columns), ["Sample_Date"])

    def test_mixed_type_object_column_falls_back_to_str(self):
        df = pd.DataFrame({"g": [1, "a", 2.5]})
        self.store.put_df(self.sid, "df", df)
        self.assertEqual(self.store.get_df(self.sid, "df")["g"].tolist(), ["1", "a", "2.5"])

    def test_missing_key_raises_state_missing(self):
        with self.assertRaises(StateMissing):
            self.store.get_df(self.sid, "df")
        with self.assertRaises(StateMissing):
            self.store.get_session(self.sid)

    def test_get_slides_ttl(self):
        self.store.put_json(self.sid, "meta", {"a": 1}, ttl=5)
        self.store.get_json(self.sid, "meta")
        self.assertEqual(self.store.r.data[self.store.key(self.sid, "meta")][1], 100)

    def test_get_session_touches_every_key(self):
        self.store.put_session(self.sid, session_doc())
        self.store.put_df_master(self.sid, sample_df(), "Sample_Date")
        self.store.r.data[self.store.key(self.sid, "df")][1] = 1
        self.store.get_session(self.sid)
        self.assertEqual(self.store.r.data[self.store.key(self.sid, "df")][1], 100)

    def test_working_round_trip_and_clear(self):
        pca = pd.DataFrame({"PC1": [0.1, 0.2], "Sample_Date": pd.to_datetime(["2020-01-01"] * 2)})
        pmap = pd.DataFrame({"PMAP1": [1.0, 2.0], "Sample_Date": pca["Sample_Date"]})
        ldg = pd.DataFrame({"metals": ["Zn"], "PC1": [0.9]})
        self.store.put_working(self.sid, pca, ldg, [0.7, 0.2], pmap, "Sample_Date")
        w = self.store.get_working(self.sid)
        self.assertEqual(w["expl_var"], [0.7, 0.2])
        self.assertEqual(w["df_plot_pca"]["PC1"].tolist(), [0.1, 0.2])
        self.assertEqual(w["ldg_df"]["metals"].tolist(), ["Zn"])
        self.store.clear_working(self.sid)
        with self.assertRaises(StateMissing):
            self.store.get_working(self.sid)

    def test_tokens_are_small_and_always_new(self):
        a, b = StateStore.new_token("s"), StateStore.new_token("s")
        self.assertNotEqual(a, b)
        self.assertEqual(a["sid"], "s")
        self.assertLess(len(json.dumps(a)), 100)


class TestSnapshots(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.store.put_session("s1", session_doc())
        self.store.put_df_master("s1", sample_df(), "Sample_Date")

    def test_save_list_load_round_trip(self):
        self.store.save_snapshot("s1", "alice", "run1")
        self.assertEqual(self.store.list_snapshots("alice"), ["run1"])
        self.assertEqual(self.store.list_snapshots("bob"), [])
        self.assertTrue(self.store.load_snapshot("s2", "alice", "run1"))
        self.assertEqual(self.store.get_session("s2"), session_doc())
        pd.testing.assert_frame_equal(
            self.store.get_df_master("s2"), self.store.get_df_master("s1")
        )

    def test_saved_keys_get_one_week_ttl(self):
        self.store.save_snapshot("s1", "alice", "run1")
        for part in ("df", "meta"):
            ttl = self.store.r_persist.data[f"session:alice:run1:{part}"][1]
            self.assertEqual(ttl, state_store.SNAPSHOT_TTL_SECONDS)

    def test_load_clears_stale_working_data(self):
        self.store.save_snapshot("s1", "alice", "run1")
        self.store.put_json("s2", "dr:info", {"expl_var": [1.0]})
        self.store.load_snapshot("s2", "alice", "run1")
        self.assertFalse(self.store.exists("s2", "dr:info"))

    def test_load_unknown_returns_false(self):
        self.assertFalse(self.store.load_snapshot("s2", "alice", "nope"))

    def test_save_without_state_raises(self):
        with self.assertRaises(StateMissing):
            self.store.save_snapshot("empty-sid", "alice", "run1")

    def test_list_escapes_glob_characters_in_user_id(self):
        self.store.save_snapshot("s1", "al*ce", "run1")
        self.assertEqual(self.store.list_snapshots("al*ce"), ["run1"])
        self.assertEqual(self.store.list_snapshots("alice"), [])


class TestBundle(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.store.put_session("s1", session_doc())
        self.store.put_df_master("s1", sample_df(), "Sample_Date")

    def test_bundle_contains_exactly_df_meta_and_provenance(self):
        with zipfile.ZipFile(io.BytesIO(self.store.export_bundle("s1"))) as zf:
            self.assertEqual(
                sorted(zf.namelist()), ["df.parquet", "meta.json", "provenance.json"]
            )

    def test_bundle_round_trip_into_new_sid(self):
        self.store.put_json("s2", "dr:info", {"expl_var": [1.0]})
        self.store.import_bundle("s2", self.store.export_bundle("s1"))
        self.assertEqual(self.store.get_session("s2"), session_doc())
        pd.testing.assert_frame_equal(
            self.store.get_df_master("s2"), self.store.get_df_master("s1")
        )
        self.assertFalse(self.store.exists("s2", "dr:info"))

    def test_import_rejects_incomplete_or_invalid_bundle(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("meta.json", "{}")
        with self.assertRaises(ValueError):
            self.store.import_bundle("s2", buf.getvalue())
        with self.assertRaises(Exception):
            self.store.import_bundle("s2", b"not a zip")
        self.assertFalse(self.store.exists("s2", "df"))

    def test_import_rejects_non_session_meta(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("df.parquet", self.store.get_bytes("s1", "df"))
            zf.writestr("meta.json", "{}")
        with self.assertRaises(ValueError):
            self.store.import_bundle("s2", buf.getvalue())
        self.assertFalse(self.store.exists("s2", "df"))


if __name__ == "__main__":
    unittest.main()
