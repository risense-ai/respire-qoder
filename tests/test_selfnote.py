"""SelfNote cadence, native Runtime evidence, strict payload and generation consumption."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from runtime_fixture import ID, PARENT, R

OLD = "33333333-3333-3333-3333-333333333333"
R1, R2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
REV1, REV2 = "sha256:" + "a" * 64, "sha256:" + "b" * 64
OLD_CONTENT = "I keep answers plain and grounded, never dramatic."
NEW_CONTENT = "Every sentence cites an evidence id or the prior note."


def stamp(hours):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + hours * 3600))


def cfg(**over):
    return dict(R.DEFAULTS, **over)


def list_doc():
    return {"items": [
        {"id": OLD, "category": "self", "project": "selfnote:qoder", "created_at": stamp(-50), "content": OLD_CONTENT},
        {"id": R2, "category": "context", "importance": "important", "created_at": stamp(-60), "title": "beta recent fact"},
        {"id": R1, "category": "context", "importance": "important", "created_at": stamp(-80), "title": "alpha recent fact"},
        {"id": ID, "category": "context", "importance": "important", "created_at": stamp(-400), "title": "stale"},
        {"id": PARENT, "category": "context", "importance": "trivial", "created_at": stamp(-70), "title": "trivial"},
    ]}


def engine_stub():
    engine = Mock()
    engine.request.return_value = list_doc()
    engine.recall.return_value = {"hits": [
        {"memory": {"id": rid, "title": title}, "score": .9,
         "evidence": {"record_revision": rev}}
        for rid, title, rev in ((R2, "beta recent fact", REV2), (R1, "alpha recent fact", REV1))]}
    return engine


class SelfnoteCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="selfnote-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state_path = self.root / "selfnote.json"
        env = patch.dict(os.environ, RESPITE_SELFNOTE_STATE=str(self.state_path),
                         RESPITE_LOG=str(self.root / "log"), QODER_PLUGIN_DATA=str(self.root / "data"),
                         RESPITE_NUDGE_STATE=str(self.root / "counter"), RESPITE_TURN_STATE=str(self.root / "turns"))
        env.start()
        self.addCleanup(env.stop)
        self.engine = engine_stub()

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}

    def write_state(self, **values):
        self.state_path.write_text(json.dumps(values), encoding="utf-8")

    def seed_awaiting(self, **over):
        values = dict(awaiting=True, whitelist={R1: {"t": "alpha", "rev": REV1}}, old_id=OLD, old_content=OLD_CONTENT)
        values.update(over)
        self.write_state(**values)

    def seed_due(self, **over):
        values = dict(last_fire_ms=(time.time() - 200 * 3600) * 1000, sessions=25, last_session="previous")
        values.update(over)
        self.write_state(**values)

    def payload(self, **over):
        values = dict(title=R.SELFNOTE_TITLE, category="self", importance="important", memory_contract=1,
                      project="selfnote:qoder", content=NEW_CONTENT, summary="short summary",
                      source_refs=[{"id": R1, "revision": REV1, "required": True}],
                      valid_until="2027-06-01T00:00:00.000Z", supersedes=OLD)
        values.update(over)
        return values

    def guard(self, **over):
        return R.selfnote_guard(self.payload(**over), cfg(selfnote=True))


class DefaultsAndHelpers(SelfnoteCase):
    def test_defaults_are_off_and_dry(self):
        for key, expected in (("selfnote", False), ("selfnote_dry_run", True), ("selfnote_inject", False),
                              ("selfnote_every_sessions", 20), ("selfnote_every_hours", 168),
                              ("selfnote_min_hours", 24), ("selfnote_max_chars", 1200), ("selfnote_inject_chars", 300)):
            self.assertEqual(R.DEFAULTS[key], expected)

    def test_extract_head_respects_cap(self):
        self.assertLessEqual(len(R.extract_head("x" * 500, 30)), 30)
        self.assertEqual(R.extract_head("Short fact stated! " + "padding " * 10, 70), "Short fact stated!")


class EvidencePipeline(SelfnoteCase):
    def test_ok_orders_by_recency_and_drops_non_citable(self):
        whitelist, old_id, content, reason = R.selfnote_evidence(self.engine, cfg(), time.time() - 168 * 3600)
        self.assertEqual(reason, "ok")
        self.assertEqual(list(whitelist), [R2, R1])
        self.assertEqual(whitelist[R1]["rev"], REV1)
        self.assertEqual((old_id, content), (OLD, OLD_CONTENT))
        self.engine.request.assert_called_once_with("GET", "/v1/memories?limit=100")

    def test_no_recent_keeps_old_version(self):
        whitelist, old_id, _, reason = R.selfnote_evidence(self.engine, cfg(), time.time())
        self.assertEqual((whitelist, old_id, reason), ({}, OLD, "no_recent"))
        self.engine.recall.assert_not_called()

    def test_no_citable_when_recall_confirms_nothing(self):
        self.engine.recall.return_value = {"hits": []}
        self.assertEqual(R.selfnote_evidence(self.engine, cfg(), time.time() - 168 * 3600)[-1], "no_citable")

    def test_list_failure_is_fail(self):
        self.engine.request.side_effect = RuntimeError("down")
        self.assertEqual(R.selfnote_evidence(self.engine, cfg(), time.time())[-1], "fail")

    def test_evidence_cap(self):
        whitelist, *_ = R.selfnote_evidence(self.engine, cfg(selfnote_evidence_limit=1), time.time() - 168 * 3600)
        self.assertEqual(list(whitelist), [R2])

    def test_superseded_and_uncitable_revisions_are_excluded(self):
        self.engine.recall.return_value["hits"][0]["memory"]["superseded_by"] = OLD
        self.engine.recall.return_value["hits"][1]["evidence"]["record_revision"] = "invalid"
        self.assertEqual(R.selfnote_evidence(self.engine, cfg(), time.time() - 168 * 3600)[-1], "no_citable")


class Directive(SelfnoteCase):
    def test_directive_carries_contract_evidence_and_command(self):
        text = R.selfnote_directive(cfg(), {R1: {"t": "alpha", "rev": REV1}}, OLD, OLD_CONTENT)
        for value in ("selfNote generation", f"id={R1}", f"rev={REV1}", OLD, "memory_contract", '"category": "self"', OLD_CONTENT):
            self.assertIn(value, text)
        self.assertNotIn("rsrs ", text)
        self.assertIn("write", text)

    def test_directive_without_previous_version_omits_supersedes(self):
        text = R.selfnote_directive(cfg(), {R1: {"t": "alpha", "rev": REV1}}, "", "")
        self.assertNotIn('"supersedes":', text.split("Run EXACTLY ONE command", 1)[1])
        self.assertIn("first selfNote", text)


class StepCadence(SelfnoteCase):
    def test_off_returns_without_touching_engine_or_state(self):
        self.assertEqual(R.selfnote_step({"session_id": "s"}, cfg(), self.engine), "")
        self.engine.request.assert_not_called()
        self.assertFalse(self.state_path.exists())

    def test_first_run_only_starts_the_clock(self):
        self.assertEqual(R.selfnote_step({"session_id": "s"}, cfg(selfnote=True), self.engine), "")
        self.assertGreater(self.state()["last_fire_ms"], 0)
        self.assertEqual(self.state()["sessions"], 1)
        self.engine.request.assert_not_called()

    def test_floor_blocks_due_but_not_permanently(self):
        self.seed_due(last_fire_ms=(time.time() - 2 * 3600) * 1000)
        self.assertEqual(R.selfnote_step({"session_id": "s"}, cfg(selfnote=True), self.engine), "")
        self.engine.request.assert_not_called()
        self.assertEqual(self.state()["sessions"], 26)

    def test_due_fires_one_directive_and_resets_window(self):
        self.seed_due()
        out = R.selfnote_step({"session_id": "s"}, cfg(selfnote=True), self.engine)
        self.assertEqual(json.loads(out)["decision"], "deny")
        self.assertEqual(list(self.state()["whitelist"]), [R2, R1])
        self.assertTrue(self.state()["awaiting"])
        self.assertEqual(self.state()["sessions"], 0)
        self.engine.reset_mock()
        self.assertEqual(R.selfnote_step({"session_id": "next"}, cfg(selfnote=True), self.engine), "")
        self.engine.request.assert_not_called()

    def test_weekly_trigger_without_session_threshold(self):
        self.seed_due(sessions=0)
        out = R.selfnote_step({"session_id": "s"}, cfg(selfnote=True, selfnote_every_sessions=0), self.engine)
        self.assertEqual(json.loads(out)["decision"], "deny")

    def test_engine_fault_burns_window_quietly(self):
        self.seed_due()
        self.engine.request.side_effect = RuntimeError("down")
        self.assertEqual(R.selfnote_step({"session_id": "s"}, cfg(selfnote=True), self.engine), "")
        self.assertFalse(self.state()["awaiting"])
        self.assertEqual(self.state()["whitelist"], {})
        self.assertEqual(R.selfnote_step({"session_id": "next"}, cfg(selfnote=True), self.engine), "")
        self.engine.request.assert_called_once()

    def test_no_recent_clears_awaiting(self):
        self.seed_due()
        self.engine.request.return_value = {"items": []}
        self.assertEqual(R.selfnote_step({"session_id": "s"}, cfg(selfnote=True), self.engine), "")
        self.assertFalse(self.state()["awaiting"])


class GuardValidation(SelfnoteCase):
    def test_valid_write_passes(self):
        self.seed_awaiting()
        self.assertEqual(self.guard(), "")

    def test_no_awaiting_and_empty_whitelist_deny(self):
        for values in ({"awaiting": False}, {"whitelist": {}}):
            self.seed_awaiting(**values)
            self.assertIn("awaiting", self.guard())

    def test_disabled_even_with_awaiting(self):
        self.seed_awaiting()
        self.assertIn("disabled", R.selfnote_guard(self.payload(), cfg()))

    def test_fixed_fields_enforced(self):
        self.seed_awaiting()
        for field, bad in (("title", "persona"), ("project", "other"), ("importance", "trivial"),
                           ("category", "context"), ("memory_contract", 0)):
            self.assertTrue(self.guard(**{field: bad}), field)

    def test_content_rules(self):
        self.seed_awaiting()
        for content, reason in (("x" * 1201, "exceeds"), (R.SELFNOTE_START, "markers"),
                                ("password: hunter2", "secret"), ("  ", "empty")):
            self.assertIn(reason, self.guard(content=content))

    def test_source_refs_rules(self):
        self.seed_awaiting()
        for refs in (None, [], "not an array", [{"id": ID, "revision": REV1, "required": True}],
                     [{"id": R1, "revision": REV2, "required": True}],
                     [{"id": R1, "revision": REV1, "required": "yes"}],
                     [{"id": "deadbeef", "revision": REV1, "required": True}],
                     [{"id": R1, "revision": REV1, "required": True}] * 2):
            self.assertTrue(self.guard(source_refs=refs), refs)

    def test_supersedes_chain(self):
        self.seed_awaiting()
        self.assertIn("required", self.guard(supersedes=""))
        self.assertIn("previous version", self.guard(supersedes=R2))
        self.seed_awaiting(old_id="", old_content="")
        self.assertIn("no previous version", self.guard())

    def test_valid_until_and_summary(self):
        self.seed_awaiting()
        self.assertIn("valid_until", self.guard(valid_until="2027-06-01"))
        self.assertIn("summary", self.guard(summary="s" * 121))
        self.assertIn("secret", self.guard(summary="password: example"))

    def test_duplicate_and_rephrase_of_old(self):
        self.seed_awaiting()
        self.assertIn("duplicate", self.guard(content=OLD_CONTENT))
        self.assertIn("rephrase", self.guard(content=OLD_CONTENT + " indeed"))

    def test_bypass_and_unknown_fields(self):
        self.seed_awaiting()
        for field, value in (("force", True), ("parent_id", R1), ("merge_ids", [R1])):
            self.assertIn("unsupported", self.guard(**{field: value}))


class WriteFlow(SelfnoteCase):
    def test_passing_guard_does_not_consume_until_execution(self):
        self.seed_awaiting()
        command = R.write_command("write", self.payload())
        with patch.object(R, "load_config", lambda: cfg(selfnote=True)), patch.object(R, "runtime_client", lambda: self.engine):
            self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")
        self.assertTrue(self.state()["awaiting"])
        R.execute_write(self.engine, "write", self.payload(), cfg(selfnote=True))
        self.assertFalse(self.state()["awaiting"])
        self.assertEqual(self.state()["whitelist"], {})
        with self.assertRaisesRegex(ValueError, "awaiting"):
            R.execute_write(self.engine, "write", self.payload(), cfg(selfnote=True))

    def test_failing_write_denies_and_keeps_awaiting(self):
        self.seed_awaiting()
        with self.assertRaises(ValueError):
            R.execute_write(self.engine, "write", self.payload(source_refs=[]), cfg(selfnote=True))
        self.assertTrue(self.state()["awaiting"])
        self.engine.request.assert_not_called()

    def test_failed_consumption_prevents_submission(self):
        self.seed_awaiting()
        with patch.object(R.os, "replace", side_effect=OSError("disk fault")):
            with self.assertRaises(OSError):
                R.execute_write(self.engine, "write", self.payload(), cfg(selfnote=True))
        self.engine.request.assert_not_called()

    def test_ordinary_important_write_still_requires_parent(self):
        self.seed_awaiting()
        with self.assertRaisesRegex(ValueError, "parent"):
            R.execute_write(self.engine, "write", {"content": "body", "importance": "important"}, cfg(selfnote=True))
        self.assertTrue(self.state()["awaiting"])


class Injection(SelfnoteCase):
    def test_default_and_dry_run_never_call_engine(self):
        for c in (cfg(), cfg(selfnote=True, selfnote_inject=True)):
            self.assertEqual(R.selfnote_inject(c, self.engine), "")
        self.engine.request.assert_not_called()

    def test_renders_one_managed_block(self):
        block = R.selfnote_inject(cfg(selfnote=True, selfnote_inject=True, selfnote_dry_run=False), self.engine)
        self.assertEqual(block, R.SELFNOTE_START + "\n" + R.extract_head(OLD_CONTENT, 300) + "\n" + R.SELFNOTE_END)
        self.assertLessEqual(len(OLD_CONTENT), 300)
        self.assertIn("type=self", self.engine.request.call_args.args[1])

    def test_no_record_and_fault_skip_quietly(self):
        self.engine.request.return_value = {"items": []}
        c = cfg(selfnote=True, selfnote_inject=True, selfnote_dry_run=False)
        self.assertEqual(R.selfnote_inject(c, self.engine), "")
        self.engine.request.side_effect = RuntimeError("down")
        self.assertEqual(R.selfnote_inject(c, self.engine), "")


class OnStopIntegration(SelfnoteCase):
    def test_stop_hook_active_skips_everything(self):
        self.assertEqual(R.on_stop({"stop_hook_active": True}, cfg(selfnote=True), self.engine), "")
        self.engine.request.assert_not_called()

    def test_default_config_falls_through_to_nudge_path(self):
        self.assertEqual(R.on_stop({"session_id": "s"}, cfg(), self.engine), "")
        self.engine.request.assert_not_called()

    def test_due_stop_returns_generation_directive(self):
        self.seed_due()
        output = R.on_stop({"session_id": "s"}, cfg(selfnote=True), self.engine)
        self.assertIn("selfNote generation", json.loads(output)["reason"])
        self.assertTrue(self.state()["awaiting"])


if __name__ == "__main__":
    unittest.main()
