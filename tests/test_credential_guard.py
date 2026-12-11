"""Exercise the real hook over isolated HTTP; credentials must cause zero traffic."""
import unittest
from runtime_fixture import RuntimeCase

SECRET = "sk-" + "q7xkwm2vbnr8tzc41p9e"


class CredentialGuard(RuntimeCase):
    def positive_control(self):
        before = len(self.calls)
        output = self.call(prompt="runtime envelope structure recall")
        self.assertGreater(len(self.calls), before, "Live HTTP fixture must record normal input")
        self.assertEqual(self.calls[-1][0:2], ("POST", "/v1/memories/recall"))
        self.assertEqual(self.calls[-1][2], {"query": "runtime envelope structure recall", "top_k": 20})
        self.assertIn("matched 1 item(s)", output)
        self.assertIn("[0.90] spy", output)

    def test_normal_input_requires_live_spy(self):
        self.positive_control()

    def test_credential_has_zero_calls_and_no_disclosure(self):
        self.positive_control()
        before = list(self.calls)
        output = self.call(prompt="api_key = " + SECRET + " store this")
        self.assertIn("contains a credential", output)
        self.assertEqual(self.calls, before)
        self.assertNotIn(SECRET, output + (self.root / "hook.log").read_text(encoding="utf-8"))
        skipped = [event for event in self.events() if event["out"] == "secret_skip"]
        self.assertEqual(len(skipped), 1)
        self.assertNotIn("d", skipped[0])

    def test_store_prefix_credential_is_blocked(self):
        self.positive_control()
        before = list(self.calls)
        credential = "private-" + "fixture"
        output = self.call(prompt="记：数据库密码 = " + credential)
        self.assertIn("contains a credential", output)
        self.assertEqual(self.calls, before)
        self.assertNotIn(credential, output + (self.root / "hook.log").read_text(encoding="utf-8"))

    def test_dead_spy_must_fail_positive_control(self):
        self.overrides["POST", "/v1/memories/recall"] = (503, {})
        with self.assertRaises(AssertionError):
            self.positive_control()


if __name__ == "__main__":
    unittest.main(verbosity=2)
