"""Offline behavior suite for the installed hooks and Runtime-only metrics."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from runtime_fixture import R, ROOT, RuntimeCase


class HookBehavior(RuntimeCase):
    def test_session_rules_and_model_progress(self):
        output = self.call(event="SessionStart")
        self.assertIn("memory discipline", output)
        self.assertIn(("GET", "/v1/models/progress"), [call[:2] for call in self.calls])
        self.assertNotIn("npm", output)
        self.assertNotIn("rsrs ", output)

    def test_runtime_unavailable_does_not_claim_empty_store(self):
        self.overrides["GET", "/v1/health"] = (503, {})
        output = self.call(event="SessionStart")
        self.assertIn("Runtime is unavailable", output)
        self.assertEqual(len(self.calls), 1)

    def test_disabled_rules_and_layer_make_no_requests(self):
        self.config["session_rules"] = False
        self.assertEqual(self.call(event="SessionStart"), "")
        self.config["enabled"] = False
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            self.assertEqual(self.call(event=event), "")
        self.assertEqual(self.calls, [])

    def test_bad_empty_short_internal_and_nomem_prompts_do_not_recall(self):
        for prompt in (None, {}, "", "x", "/nomem real turn", "#nomem turn", "Recap: internal"):
            self.assertEqual(self.call(prompt=prompt), "")
        self.assertEqual(self.calls, [])

    def test_sentence_defers_and_keyword_prompt_recalls(self):
        self.assertIn("recall pending", self.call(prompt="Why did this fail?"))
        self.assertEqual(self.calls, [])
        self.assertIn("auto-recall", self.call(prompt="runtime scope mismatch"))
        self.assertEqual(self.calls[-1][2]["query"], "runtime scope mismatch")

    def test_skill_prefix_and_sentence_switch(self):
        self.assertIn("auto-recall", self.call(prompt="$skill: respire runtime scope"))
        self.assertEqual(self.calls[-1][2]["query"], "runtime scope")
        self.config["defer_sentence"] = False
        self.assertIn("auto-recall", self.call(prompt="Why did this fail?"))
        self.assertEqual(self.calls[-1][2]["query"], "Why did this fail?")

    def test_threshold_empty_recall_and_errors(self):
        self.config["recall_threshold"] = 1.0
        self.assertEqual(self.call(prompt="runtime scope"), "")
        self.hits = []
        self.assertEqual(self.call(prompt="runtime scope"), "")
        self.overrides["POST", "/v1/memories/recall"] = (403, {})
        self.assertEqual(self.call(prompt="runtime scope"), "")
        self.assertEqual(self.events()[-1]["out"], "error")

    def test_title_only_budget_and_limit(self):
        self.hits = [{"memory": {"id": f"{i:032x}", "title": "fact " + "x" * 50,
                                 "content": "body must not be injected"}, "score": .9} for i in range(30)]
        output = self.call(prompt="runtime scope")
        self.assertLessEqual(len(output), self.config["budget_chars"])
        self.assertLessEqual(output.count("- ["), 20)
        self.assertNotIn("body must not be injected", output)

    def test_due_uses_native_list_and_only_counts(self):
        self.config["due_check"] = True
        self.due = [{"id": "must stay private"}] * 3
        output = self.call(prompt="runtime scope")
        self.assertTrue(output.endswith("【respire · due】3 条待复核"))
        self.assertNotIn("must stay private", output)
        self.assertIn(("GET", "/v1/reviews/due"), [call[:2] for call in self.calls])
        self.overrides["GET", "/v1/reviews/due"] = (403, {})
        self.assertNotIn("条待复核", self.call(prompt="runtime scope"))

    def test_early_return_prompts_do_not_run_maintenance(self):
        self.config.update(due_check=True, consolidate_check=True)
        for prompt in ("store: fact", "/nomem turn", "Recap: internal", "x", "password: sample"):
            self.call(prompt=prompt)
        self.assertEqual(self.calls, [])

    def test_consolidation_counter_audit_and_cooldown(self):
        self.config["consolidate_check"] = True
        self.counter["count"] = 30
        self.audit["orphans"] = ["private id"]
        with patch.dict(os.environ, QODER_PLUGIN_DATA=str(self.root), RESPITE_LOG=str(self.root / "hook.log")):
            R.consolidate_step(self.client(), self.config)
            R.consolidate_step(self.client(), self.config)
        routes = [call[1] for call in self.calls]
        self.assertEqual(routes.count("/v1/organize/resort-status"), 1)
        self.assertEqual(routes.count("/v1/organize/audit"), 1)
        log = (self.root / "hook.log").read_text(encoding="utf-8")
        self.assertIn("orphans=1", log)
        self.assertNotIn("private id", log)

    def test_consolidation_zero_counter_and_failed_counter_never_audit(self):
        self.config["consolidate_check"] = True
        with patch.dict(os.environ, QODER_PLUGIN_DATA=str(self.root)):
            R.consolidate_step(self.client(), self.config)
            (self.root / "consolidate.json").unlink()
            self.overrides["GET", "/v1/organize/resort-status"] = (500, {})
            R.consolidate_step(self.client(), self.config)
        self.assertNotIn("/v1/organize/audit", [call[1] for call in self.calls])

    def test_stop_default_throttle_and_no_ttl(self):
        self.config["store_nudge_every"] = 4
        for _ in range(3):
            self.assertEqual(self.call(event="Stop"), "")
        self.assertEqual(json.loads(self.call(event="Stop"))["decision"], "deny")
        self.config["store_nudge_every"] = 1
        latch = next((self.root / "turns").glob(".latch_*"))
        os.utime(latch, (100, 100))
        self.assertEqual(self.call(event="Stop"), "")
        self.call(prompt="/nomem new turn")
        self.assertEqual(json.loads(self.call(event="Stop"))["decision"], "deny")
        self.assertEqual(self.calls, [])

    def test_query_log_owner_handshake_and_no_text_replay(self):
        doc = self.client().query_log()
        self.assertEqual(doc["stats"]["total"], 5)
        self.assertEqual([call[3] for call in self.calls if call[1] == "/v1/query-log"], ["Bearer fixture-owner-lease"])
        spec = importlib.util.spec_from_file_location("ab_metrics_live", ROOT / "scripts/ab_metrics.py")
        ab = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ab)
        with patch.object(R, "runtime_client", self.client):
            with self.assertRaisesRegex(ValueError, "metadata only"):
                ab.load_batch(SimpleNamespace(queries_file=None, source="query-log", max_queries=20), R)

    def test_state_prune_caps_files_and_preserves_current_session(self):
        turns = self.root / "turns"
        turns.mkdir()
        paths = [turns / f"st_{index:04d}.json" for index in range(132)]
        for index, path in enumerate(paths):
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (100 + index, 100 + index))
        unrelated = [turns / name for name in ("state.json", "st_pending.json.tmp", ".latch_session")]
        for path in unrelated:
            path.write_text("keep", encoding="utf-8")

        with patch.dict(os.environ, self.env):
            R._state_prune(str(paths[0]))

        remaining = {path.name for path in turns.glob("st_*.json")}
        self.assertEqual(len(remaining), 128)
        self.assertEqual(remaining, {paths[0].name} | {path.name for path in paths[5:]})
        for path in unrelated:
            self.assertEqual(path.read_text(encoding="utf-8"), "keep")

    def test_metrics_recall_errors_propagate(self):
        spec = importlib.util.spec_from_file_location("ab_metrics_live", ROOT / "scripts/ab_metrics.py")
        ab = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ab)
        with patch.object(R, "runtime_client", self.client), patch.object(R, "load_config", lambda: self.config):
            render, reference = ab.make_live_fns(R, [5, 20])
            self.assertIn("auto-recall", render("runtime scope", 5)[0])
            self.assertEqual(reference("runtime scope"), [self.hits[0]["memory"]["id"][:8]])
            self.overrides["POST", "/v1/memories/recall"] = (500, {})
            with self.assertRaises(Exception):
                reference("other scope")
            with self.assertRaises(Exception):
                render("other scope", 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
