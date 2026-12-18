"""End-to-end callback tests for the server-side state flow, run against an
in-memory fake Redis: upload -> confirm -> apply -> plot, custom group,
save/load, zip download/upload, and expiry."""

import base64
import io
import json
import unittest
import zipfile
from unittest.mock import patch

import dash
import numpy as np
import pacmap
from dash.exceptions import PreventUpdate

from app.src.provenance import dataset_hash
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

        plot_inputs = (working_t, None, "Grp", "Grp", [2020, 2020], None)
        fig_pca, _ = self.app.plot_pca_biplot(*plot_inputs, "PC1", "PC2", meta_t)
        fig_pmap, _ = self.app.plot_pmap_biplot(*plot_inputs, meta_t, 5)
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

    def _track(self, trigger, pca=None, pmap=None, current=None):
        prop = "value" if trigger.startswith(("plot-group", "date-range", "pca-")) else "data"
        if trigger in ("pca-plot", "pmap-plot", "map"):
            prop = "selectedData"
        with _fake_callback_context(f"{trigger}.{prop}"):
            return self.app.track_plot_selection(
                pca, pmap, None, None, "Grp", "Grp", [2020, 2020], None, "PC1", "PC2", current
            )

    def test_latest_biplot_selection_wins(self):
        pca = {"points": [{"customdata": ["S0", "a"]}]}
        pmap = {"points": [{"customdata": ["S1", "b"]}, {"customdata": ["S2", "c"]}]}
        self.assertEqual(
            self._track("pmap-plot", pca, pmap, {"plot": "pca-plot", "entity_ids": ["a"]}),
            {"plot": "pmap-plot", "entity_ids": ["b", "c"]},
        )
        self.assertEqual(
            self._track("pca-plot", pca, pmap, {"plot": "pmap-plot", "entity_ids": ["b"]}),
            {"plot": "pca-plot", "entity_ids": ["a"]},
        )

    def test_any_biplot_redraw_forgets_selection(self):
        pca = {"points": [{"customdata": ["S0", "a"]}]}
        current = {"plot": "pca-plot", "entity_ids": ["a"]}
        for trigger in (
            "working-data",
            "map",
            "plot-group-dropdown-1",
            "plot-group-dropdown-2",
            "date-range-slider",
            "custom-color-overrides",
            "pca-x-component",
            "pca-y-component",
        ):
            with self.subTest(trigger=trigger):
                self.assertIsNone(self._track(trigger, pca, current=current))

    def test_deselect_only_clears_the_plot_that_holds_the_selection(self):
        current = {"plot": "pmap-plot", "entity_ids": ["b"]}
        with self.assertRaises(dash.exceptions.PreventUpdate):
            self._track("pca-plot", current=current)
        self.assertIsNone(self._track("pmap-plot", current=current))

    def test_group_from_selection_lists_only_stored_ids_within_date_filter(self):
        _, session_t, *_ = self._upload_and_confirm()
        ids = self.store.get_df_master(self.sid)["ENTITY_ID"].tolist()
        selection = {"plot": "pca-plot", "entity_ids": [ids[3], ids[1], ids[3]]}
        populate = self.app.populate_custom_group_from_selection
        self.assertEqual(populate(1, selection, session_t, None)[2], [ids[3], ids[1]])
        self.assertEqual(populate(1, None, session_t, None)[2], [])

        doc = self.store.get_session(self.sid)
        kept_date = ids[1].split("_")[1]  # ENTITY_ID is "{site}_{date}"
        self.assertNotEqual(ids[3].split("_")[1], kept_date)
        doc["plotting_data"]["date_filter_range_dropdown_value"] = [kept_date, kept_date]
        self.store.put_session(self.sid, doc)
        self.assertEqual(populate(1, selection, session_t, None)[2], [ids[1]])

    def _count_reductions(self) -> list:
        calls: list = []
        original = self.app.process_dimension_reduction

        def counting(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        self.app.process_dimension_reduction = counting
        self.addCleanup(setattr, self.app, "process_dimension_reduction", original)
        return calls

    def _apply_with(
        self, session_t, sid=None, features=("Zn", "Cu", "Pb"), locs=10, n=5, dates=(None, None)
    ):
        loc_ids = [f"S{i}" for i in range(locs)]
        with _fake_callback_context("apply-button.n_clicks"):
            working, _, _ = self.app.process_working_data(
                1, session_t, list(features), loc_ids, n, "Grp", "Grp", "Grp", *dates
            )
        self.assertIsNotNone(working)
        return self.store.get_working(sid or self.sid)

    def test_repeat_apply_reuses_cached_reduction(self):
        _, session_t, *_ = self._upload_and_confirm()
        calls = self._count_reductions()
        first = self._apply_with(session_t)
        self.store.clear_working(self.sid)
        again = self._apply_with(session_t, features=("Pb", "Zn", "Cu"))
        self.assertEqual(len(calls), 1)
        for name in ("df_plot_pca", "ldg_df", "df_plot_pmap"):
            self.assertTrue(first[name].equals(again[name]), name)
        self.assertEqual(first["expl_var"], again["expl_var"])

    def test_each_changed_input_recomputes(self):
        _, session_t, *_ = self._upload_and_confirm()
        calls = self._count_reductions()
        self._apply_with(session_t)
        self._apply_with(session_t, features=("Zn", "Cu"))
        self._apply_with(session_t, locs=9)
        self._apply_with(session_t, n=6)
        self._apply_with(session_t, dates=("2020-01-01", "2020-10-31"))
        ids = self.store.get_df_master(self.sid)["ENTITY_ID"].tolist()
        session_t = self.app.finalize_custom_group(1, "Mine", {"Low": ids[:10]}, session_t)[0]
        self.assertIn("Mine", self._apply_with(session_t)["df_plot_pca"].columns)
        self.assertEqual(len(calls), 6)

    def test_partly_evicted_cache_entry_recomputes(self):
        _, session_t, *_ = self._upload_and_confirm()
        calls = self._count_reductions()
        self._apply_with(session_t)
        del self.store.r.data[next(k for k in self.store.r.data if k.startswith("wq:cache:"))]
        self._apply_with(session_t)
        self.assertEqual(len(calls), 2)

    def test_second_page_hits_the_shared_cache(self):
        _, session_t, *_ = self._upload_and_confirm()
        calls = self._count_reductions()
        self._apply_with(session_t)
        self.sid = "sid-second"
        _, session_t, *_ = self._upload_and_confirm()
        self._apply_with(session_t)
        self.assertEqual(len(calls), 1)

    def test_pacmap_reused_while_numeric_input_is_unchanged(self):
        _, session_t, *_ = self._upload_and_confirm()
        with patch.object(pacmap.PaCMAP, "fit_transform", autospec=True) as fit:
            fit.side_effect = lambda _, x: np.arange(2 * len(x), dtype=np.float32).reshape(-1, 2)
            first = self._apply_with(session_t)
            ids = self.store.get_df_master(self.sid)["ENTITY_ID"].tolist()
            session_t = self.app.finalize_custom_group(1, "Mine", {"Low": ids[:10]}, session_t)[0]
            again = self._apply_with(session_t)
            self.assertEqual(fit.call_count, 1)
            self.assertIn("Mine", again["df_plot_pmap"].columns)
            for name in ("PMAP1", "PMAP2"):
                self.assertTrue(first["df_plot_pmap"][name].equals(again["df_plot_pmap"][name]))
            applies = [e for e in self._events() if e["type"] == "apply"]
            self.assertEqual(
                [e["fit"]["pacmap"]["reused_embedding"] for e in applies], [False, True]
            )

            self._apply_with(session_t, n=6)  # neighbours
            self._apply_with(session_t, locs=9)  # rows
            self._apply_with(session_t, features=("Zn", "Cu"))  # values
            self.assertEqual(fit.call_count, 4)

    def test_axis_change_keeps_only_a_pacmap_selection(self):
        def track(trigger, current):
            with _fake_callback_context(trigger):
                return self.app.track_plot_selection(*[None] * 10, current)

        pmap = {"plot": "pmap-plot", "entity_ids": ["a"]}
        with self.assertRaises(PreventUpdate):
            track("pca-x-component.value", pmap)
        self.assertIsNone(track("pca-x-component.value", {**pmap, "plot": "pca-plot"}))
        self.assertIsNone(track("working-data.data", pmap))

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

    # -- pending changes -----------------------------------------------------
    def _applied_session(self):
        """Upload and Apply; returns (session token, on-screen Apply inputs)."""
        meta_t, session_t, *_ = self._upload_and_confirm()
        _, session_t, _ = self._apply(meta_t, session_t)
        return session_t, self._screen(session_t)

    def _screen(self, session_t) -> list:
        """What the five Apply inputs show once the session's callbacks have run."""
        dropdowns = self.app.update_dropdowns(session_t)
        dates = self.app.update_date_filter_picker(session_t)[1:3]
        return [dropdowns[7], dropdowns[9], dropdowns[10], *dates]

    def _request(self, button, session_t, inputs):
        clicks = [1 if b == button else None for b in self.app._EXPORT_TARGETS]
        with _fake_callback_context(f"{button}.n_clicks"):
            return self.app.request_export(*clicks, session_t, *inputs)

    def _resolve(self, choice, session_t, inputs, target="session"):
        with _fake_callback_context(f"export-{choice}-button.n_clicks"):
            return self.app.resolve_export(
                1, 1, 1, 1, target, session_t, *inputs, "Grp", "Grp", "Grp"
            )

    def test_apply_records_inputs_and_new_dataset_clears_them(self):
        session_t, _ = self._applied_session()
        record = self.store.get_applied(self.sid)
        self.assertEqual(record["analytes"], ["Zn", "Cu", "Pb"])
        self.assertEqual(record["n_neighbors"], 5)
        self.assertEqual(record["dataset_sha256"], dataset_hash(self.store.get_bytes(self.sid, "df")))

        bundle = self.store.export_bundle(self.sid)
        self.app.save_session_data_to_redis(1, session_t, "alice", "run1", self.sid)
        for reload in (
            self._upload_and_confirm,
            lambda: self.store.import_bundle(self.sid, bundle),
            lambda: self.app.load_session_data(1, "alice", "run1", self.sid),
        ):
            self.store.put_applied(self.sid, record)
            reload()
            self.assertIsNone(self.store.get_applied(self.sid))

    def test_apply_button_highlighted_only_while_out_of_date(self):
        highlight = self.app.highlight_apply_button
        normal, pending = self.app.BUTTON_STYLE, self.app.APPLY_PENDING_STYLE
        self.assertEqual(highlight([], [], 15, None, None, None, None)[0], normal)

        _, session_t, *_ = self._upload_and_confirm()
        inputs = self._screen(session_t)
        self.assertEqual(highlight(*inputs, session_t, None), (pending, "Not calculated yet"))

        session_t, inputs = self._applied_session()
        self.assertEqual(highlight(*inputs, session_t, None), (normal, ""))
        inputs[0] = ["Zn", "Cu"]
        self.assertEqual(highlight(*inputs, session_t, None), (pending, "Not applied: analytes"))

    def test_export_passes_through_when_nothing_is_pending(self):
        for button, position in (("download-session-button", 6), ("download-color-mapping-button", 7)):
            session_t, inputs = self._applied_session()
            out = self._request(button, session_t, inputs)
            self.assertFalse(out[0])
            self.assertIsInstance(out[position], str)

        _, session_t, *_ = self._upload_and_confirm()  # never calculated
        out = self._request("download-session-button", session_t, self._screen(session_t))
        self.assertFalse(out[0])
        self.assertIsInstance(out[6], str)

    def test_export_opens_popup_for_changed_inputs_or_new_group(self):
        session_t, inputs = self._applied_session()
        changed = [["Zn"], *inputs[1:]]
        out = self._request("download-session-button", session_t, changed)
        self.assertEqual(out[:2], (True, "session"))
        self.assertIs(out[6], dash.no_update)
        self.assertEqual(out[5], {"display": "none"})  # no "Download without applying"

        # no custom group yet, so the groups button has nothing to guard
        self.assertFalse(self._request("download-custom-groups-button", session_t, changed)[0])

        ids = self.store.get_df_master(self.sid)["ENTITY_ID"].tolist()
        session_t = self.app.finalize_custom_group(1, "Mine", {"Low": ids[:10]}, session_t)[0]
        out = self._request("download-custom-groups-button", session_t, inputs)
        self.assertEqual(out[:2], (True, "groups"))
        self.assertEqual(out[3], "Apply and download")
        self.assertEqual(out[4], {"display": "none"})  # nothing to drop

    def test_popup_apply_recalculates_then_requests_download(self):
        session_t, inputs = self._applied_session()
        inputs[0] = ["Zn", "Cu"]
        out = self._resolve("apply", session_t, inputs)
        self.assertFalse(out[0])
        self.assertIsInstance(out[1], str)
        self.assertEqual(out[4]["sid"], self.sid)
        self.assertEqual(out[5]["sid"], self.sid)
        self.assertEqual(self.store.get_applied(self.sid)["analytes"], ["Zn", "Cu"])

    def test_popup_apply_that_fails_downloads_nothing(self):
        session_t, inputs = self._applied_session()
        inputs[2] = None
        out = self._resolve("apply", session_t, inputs)
        self.assertIs(out[1], dash.no_update)
        self.assertIn("nothing was downloaded", out[6].children)
        self.assertEqual(self.store.get_applied(self.sid)["n_neighbors"], 5)

    def test_popup_drop_restores_applied_inputs_and_cancel_does_nothing(self):
        session_t, inputs = self._applied_session()
        changed = [["Zn"], ["S0"], 10, "2020-02-01", "2020-03-01"]
        out = self._resolve("drop", session_t, changed, target="colors")
        self.assertIsInstance(out[2], str)
        self.assertEqual(list(out[7:]), inputs)

        out = self._resolve("cancel", session_t, changed)
        self.assertFalse(out[0])
        self.assertTrue(all(value is dash.no_update for value in out[1:]))

        out = self._resolve("skip", session_t, changed, target="groups")
        self.assertIsInstance(out[3], str)
        self.assertTrue(all(value is dash.no_update for value in out[7:]))

    def _events(self, sid=None) -> list:
        return self.store.get_provenance(sid or self.sid)["events"]

    def test_provenance_records_upload_apply_and_custom_group(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        self._apply(meta_t, session_t)
        _, session_t, _ = self._apply(meta_t, session_t)
        out = self.app.run_clustering_into_draft(1, "pca", 3, session_t)
        clusters = out[3]
        first, second, third = clusters
        draft = {
            "Renamed": clusters[first],
            second: clusters[second][:-1],
            "Hand": clusters[third][:1] + clusters[second][-1:],
        }
        self.app.finalize_custom_group(1, "Mine", draft, session_t)

        upload, miss, hit, group = self._events()
        self.assertEqual([upload["type"], miss["type"]], ["upload", "apply"])
        self.assertEqual(upload["column_mapping"]["numeric_clr"], ["Zn"])
        self.assertEqual([miss["cache_hit"], hit["cache_hit"]], [False, True])
        self.assertEqual(miss["fit"], hit["fit"])
        self.assertEqual(miss["fit"]["n_samples"], 30)
        self.assertEqual(miss["fit"]["pacmap"]["resolved"]["n_neighbors"], 5)
        self.assertIn("svd_solver", miss["fit"]["pca"]["params"])
        self.assertIn("numpy", miss["environment"]["libs"])
        self.assertEqual(
            [c["method"] for c in group["categories"]], ["kmeans", "kmeans_edited", "manual"]
        )
        self.assertEqual(group["kmeans_run"]["fit"]["kmeans"]["params"]["n_clusters"], 3)
        self.assertEqual([c["cluster"] for c in group["categories"]], [first, second, None])
        self.assertEqual(
            group["kmeans_run"]["changed_or_unused_clusters"],
            {second: clusters[second], third: clusters[third]},
        )
        self.assertNotIn("assignments", group["kmeans_run"])
        self.assertEqual(group["dataset_sha256_before"], miss["dataset_sha256"])
        self.assertEqual(
            group["dataset_sha256"], dataset_hash(self.store.get_bytes(self.sid, "df"))
        )
        self.assertIsNone(self.store.get_clustering(self.sid))

    def test_cancel_discards_the_kmeans_run(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        _, session_t, _ = self._apply(meta_t, session_t)
        self.app.run_clustering_into_draft(1, "clr", 2, session_t)
        self.assertIsNotNone(self.store.get_clustering(self.sid))
        self.app.cancel_custom_group_modal(1, self.sid)
        self.assertIsNone(self.store.get_clustering(self.sid))

    def test_provenance_survives_zip_and_snapshot_and_resets_on_upload(self):
        meta_t, session_t, *_ = self._upload_and_confirm()
        _, session_t, _ = self._apply(meta_t, session_t)
        events = self._events()
        bundle = self.store.export_bundle(self.sid)
        with zipfile.ZipFile(io.BytesIO(bundle)) as zf:
            text = zf.read("provenance.json").decode()
        self.assertIn('"analytes": ["Zn", "Cu", "Pb"]', text)  # lists stay on one line
        self.store.import_bundle("sid-zip", bundle)
        self.assertEqual(self._events("sid-zip"), events)
        self.app.save_session_data_to_redis(1, session_t, "alice", "run1", self.sid)
        self.app.load_session_data(1, "alice", "run1", "sid-snap")
        self.assertEqual(self._events("sid-snap"), events)
        self._upload_and_confirm()
        self.assertEqual([e["type"] for e in self._events()], ["upload"])

    def test_bundle_and_snapshot_without_history_load_and_clear_it(self):
        _, session_t, *_ = self._upload_and_confirm()
        old = io.BytesIO()
        with zipfile.ZipFile(old, "w") as zf:
            zf.writestr("df.parquet", self.store.get_bytes(self.sid, "df"))
            zf.writestr("meta.json", self.store.get_bytes(self.sid, "meta"))
        self.store.clear_provenance(self.sid)
        self.app.save_session_data_to_redis(1, session_t, "alice", "old", self.sid)

        for load in (
            lambda: self.store.import_bundle(self.sid, old.getvalue()),
            lambda: self.assertTrue(self.store.load_snapshot(self.sid, "alice", "old")),
        ):
            self.store.append_provenance(self.sid, "apply", {})
            load()
            self.assertEqual(self._events(), [])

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

        plot_inputs = ({"sid": self.sid, "ver": "x"}, None, "Grp", "Grp", [2020, 2020], None)
        for figs in (
            self.app.plot_pca_biplot(*plot_inputs, "PC1", "PC2", meta_t),
            self.app.plot_pmap_biplot(*plot_inputs, meta_t, 5),
        ):
            self.assertIn("expired", figs[1].children)

    def test_confirm_with_expired_raw_upload_keeps_modal_open_with_message(self):
        b64 = base64.b64encode(_csv().encode()).decode()
        raw_store = self.app.stage_raw_upload("data:text/csv;base64," + b64, self.sid)[0]
        self.store.r.data.clear()
        out = self.app.confirm_mapping(1, raw_store, [], [], [], [], self.sid)
        self.assertTrue(out[4])  # mapping modal stays open
        self.assertIn("expired", out[5][0].children)


if __name__ == "__main__":
    unittest.main()
