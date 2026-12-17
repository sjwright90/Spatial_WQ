"""End-to-end callback tests for the server-side state flow, run against an
in-memory fake Redis: upload -> confirm -> apply -> plot, custom group,
save/load, zip download/upload, and expiry."""

import base64
import json
import unittest

import dash
import numpy as np

from test.src.test_app_callbacks import _import_app_entrypoint, _fake_callback_context
from test.src.test_state_store import make_store

TOKEN_MAX_BYTES = 1024


def _csv() -> str:
    rng = np.random.default_rng(0)
    rows = ["Site,Date,Grp,Lon,Lat,Zn,Cu,Pb,Size"]
    for i in range(30):
        rows.append(
            f"S{i % 10},2020-{(i % 12) + 1:02d}-01,{'AB'[i % 2]},{-110 + i * 0.1:.3f},"
            f"{35 + i * 0.1:.3f},{rng.uniform(1, 9):.4f},{rng.uniform(1, 9):.4f},"
            f"{rng.uniform(1, 9):.4f},10"
        )
    return "\n".join(rows) + "\n"


ROLE_VALUES = {
    "location_id": "Site",
    "latitude": "Lat",
    "longitude": "Lon",
    "plotting_group": ["Grp"],
    "numeric_simple": ["Cu", "Pb"],
    "numeric_clr": ["Zn"],
    "date": "Date",
    "marker_symbol": None,
    "map_marker_size": "Size",
}


class TestServerSideFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _import_app_entrypoint()

    def setUp(self):
        self.store = make_store(store_cls=self.app.StateStore)
        self.app.get_state_store = lambda: self.store
        self.sid = "sid-test"

    # -- helpers -----------------------------------------------------------
    def _upload_and_confirm(self):
        b64 = base64.b64encode(_csv().encode()).decode()
        out = self.app.stage_raw_upload("data:text/csv;base64," + b64, self.sid)
        raw_store = out[0]
        self.assertNotIn("content_string", raw_store)  # CSV never rides in the browser store
        role_ids = [{"type": "role-mapping", "role": s.role.value} for s in self.app._MAPPED_ROLE_SPECS]
        role_values = [
            ROLE_VALUES.get(s.role.value, [] if s.multi else None)
            for s in self.app._MAPPED_ROLE_SPECS
        ]
        return self.app.confirm_mapping(1, raw_store, role_values, role_ids, [], [], self.sid)

    def _apply(self, meta_token, session_token):
        with _fake_callback_context("apply-button.n_clicks"):
            return self.app.process_working_data(
                1,
                session_token,
                ["Zn", "Cu", "Pb"],
                self.store.get_session(self.sid)["meta_data"]["loc_id_all"],
                5,
                "Grp",
                "Grp",
                "Grp",
                None,
                None,
            )

    # -- tests -------------------------------------------------------------
    def test_upload_confirm_apply_plot_round_trip(self):
        meta_t, session_t, working_t, alert, modal_open, _, _, overrides = self._upload_and_confirm()
        self.assertIsNone(overrides)  # new upload clears stale client-side color overrides
        for token in (meta_t, session_t):
            self.assertEqual(token["sid"], self.sid)
            self.assertLess(len(json.dumps(token)), TOKEN_MAX_BYTES)
        self.assertIsNone(working_t)
        self.assertFalse(self.store.exists(self.sid, "raw"))  # deleted on confirm
        self.assertEqual(len(self.store.get_df_master(self.sid)), 30)

        working_t, new_session_t, no_alert = self._apply(meta_t, session_t)
        self.assertLess(len(json.dumps(working_t)), TOKEN_MAX_BYTES)
        self.assertNotEqual(new_session_t, session_t)  # version changed -> Inputs re-fire
        doc = self.store.get_session(self.sid)
        self.assertEqual(doc["plotting_data"]["pmap_neighbors"], 5)
        self.assertEqual(doc["plotting_data"]["feature_selection_dropdown_value"], ["Zn", "Cu", "Pb"])

        fig_pca, fig_pmap, _ = self.app.plot_data(
            working_t, None, "Grp", "Grp", [2020, 2020], None, "PC1", "PC2", meta_t, 5
        )
        self.assertTrue(fig_pca.data)
        self.assertTrue(fig_pmap.data)

    def test_dropdowns_restore_applied_inputs_from_server_session(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        _, new_session_t, _ = self._apply(meta_t, session_t)
        dropdowns = self.app.update_dropdowns(new_session_t)
        self.assertEqual(dropdowns[10], 5)  # pmap-neighbors restored
        self.assertEqual(dropdowns[7], ["Zn", "Cu", "Pb"])  # feature selection restored

    def test_custom_group_finalize_writes_df_and_meta_and_new_tokens(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        ids = self.store.get_df_master(self.sid)["ENTITY_ID"].tolist()
        draft = {"Low": ids[:10], "High": ids[10:]}
        new_session_t, new_meta_t, _, _, _ = self.app.finalize_custom_group(1, "Mine", draft, session_t)
        self.assertNotEqual(new_session_t, session_t)
        self.assertNotEqual(new_meta_t, meta_t)
        self.assertIn("Mine", self.store.get_df_master(self.sid).columns)
        doc = self.store.get_session(self.sid)
        self.assertIn("Mine", doc["meta_data"]["cols_key_meta"]["plotting_groups"])
        self.assertIn("Mine", doc["plotting_data"]["map_group_dropdown_options"])

    def test_color_override_apply_updates_server_session(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        new_session_t, overrides, closed = self.app.apply_color_overrides(
            1, "Grp", ["#123456"], [{"type": "color-swatch-input", "value": "A"}], session_t, None
        )
        self.assertNotEqual(new_session_t, session_t)
        self.assertTrue(closed is False)
        self.assertEqual(
            self.store.get_session(self.sid)["custom_color_overrides"], {"Grp": {"A": "#123456"}}
        )

    def test_save_load_apply_reproduces_applied_inputs(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        _, session_t, _ = self._apply(meta_t, session_t)
        msg, _ = self.app.save_session_data_to_redis(1, session_t, "alice", "run1", self.sid)
        self.assertIn("Expires in 1 week", msg)
        self.app.apply_color_overrides(
            1, "Grp", ["#123456"], [{"type": "color-swatch-input", "value": "A"}], session_t, None
        )
        self.app.save_session_data_to_redis(1, session_t, "alice", "run1", self.sid)

        other = "sid-other"
        out = self.app.load_session_data(1, "alice", "run1", other)
        _, _, new_session_t, new_meta_t, working_t, overrides = out
        self.assertEqual(new_session_t["sid"], other)
        self.assertIsNone(working_t)  # working data is recomputed on Apply
        self.assertEqual(json.loads(overrides), {"Grp": {"A": "#123456"}})
        dropdowns = self.app.update_dropdowns(new_session_t)
        self.assertEqual(dropdowns[10], 5)
        self.assertEqual(dropdowns[7], ["Zn", "Cu", "Pb"])

    def test_zip_download_then_upload_into_new_page(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        self.app.apply_color_overrides(
            1, "Grp", ["#123456"], [{"type": "color-swatch-input", "value": "A"}], session_t, None
        )
        sent = self.app.download_session_as_json(1, session_t)
        self.assertTrue(sent["filename"].endswith(".zip"))
        b64 = sent["content"]
        self.assertTrue(sent["base64"])

        other = "sid-other"
        out = self.app.upload_session_bundle("data:application/zip;base64," + b64, other)
        new_session_t, new_meta_t, working_t, alert, overrides = out
        self.assertEqual(json.loads(overrides), {"Grp": {"A": "#123456"}})
        self.assertEqual(new_session_t["sid"], other)
        self.assertEqual(len(self.store.get_df_master(other)), 30)

    def test_bad_bundle_surfaces_alert_without_touching_state(self):
        out = self.app.upload_session_bundle(
            "data:application/zip;base64," + base64.b64encode(b"junk").decode(), "sid-x"
        )
        self.assertIs(out[0], dash.no_update)
        self.assertIsNotNone(out[3])
        self.assertIs(out[4], dash.no_update)
        self.assertFalse(self.store.exists("sid-x", "df"))

    def test_expired_state_surfaces_alert_on_apply_and_plot(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        self.store.r.data.clear()  # simulate expiry / eviction
        with _fake_callback_context("apply-button.n_clicks"):
            working, session, alert = self.app.process_working_data(
                1, session_t, ["Zn"], ["S0"], 5, "Grp", "Grp", "Grp", None, None
            )
        self.assertIsNone(working)
        self.assertIn("expired", alert.children)

        figs = self.app.plot_data(
            {"sid": self.sid, "ver": "x"}, None, "Grp", "Grp", [2020, 2020], None, "PC1", "PC2", meta_t, 5
        )
        self.assertIn("expired", figs[2].children)

    def test_confirm_with_expired_raw_upload_keeps_modal_open_with_message(self):
        b64 = base64.b64encode(_csv().encode()).decode()
        raw_store = self.app.stage_raw_upload("data:text/csv;base64," + b64, self.sid)[0]
        self.store.r.data.clear()
        out = self.app.confirm_mapping(1, raw_store, [], [], [], [], self.sid)
        self.assertTrue(out[4])  # mapping modal stays open
        self.assertIn("expired", out[5][0].children)


if __name__ == "__main__":
    unittest.main()
