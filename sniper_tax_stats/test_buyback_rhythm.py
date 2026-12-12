import copy
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import buyback_rhythm as rhythm


def result(amounts=None, gaps=None, quiet=30, tax="10000", tokens=None):
    amounts = amounts or [100] * 15
    gaps = gaps if gaps is not None else [60] * (len(amounts) - 1)
    tokens = tokens if tokens is not None else [1000] * len(amounts)
    rows, ts = [], 10000
    for i, amount in enumerate(amounts):
        if i:
            ts += gaps[i - 1]
        rows.append({"kind": "回购支出（含该笔手续费）", "time": rhythm.clock_text(ts),
                     "amount": str(amount), "tokens": str(tokens[i]), "tx": f"0x{i:064x}"})
    return {"project": {"name": "Test", "symbol": "TEST", "chain": "BASE", "ca": "0x" + "1" * 40,
                        "collector": "0x" + "2" * 40}, "evidence": rows,
            "window": {"snapshot": rhythm.clock_text(ts + quiet), "finished": True},
            "totals": {"tax_received": tax, "buyback_spent": str(sum(Decimal(str(x)) for x in amounts)),
                       "late_received": "99999", "currency": "VIRTUAL"}}


class EstimateTests(unittest.TestCase):
    def test_budget_and_v_rate_not_project_token_rate(self):
        r = result(tokens=list(range(500, 515)))
        m = rhythm.estimate(r)
        self.assertEqual(m["status"], "active")
        self.assertEqual(Decimal(m["spend_per_hour"]), 6000)
        self.assertEqual(m["remaining_seconds"], 5100)
        self.assertEqual(m["range_seconds"], [5100, 5100])
        self.assertEqual(m["remaining_model_budget"], "8500")

    def test_pause_boundary_and_no_live_countdown(self):
        self.assertEqual(rhythm.estimate(result(quiet=299))["status"], "active")
        m = rhythm.estimate(result(quiet=300))
        self.assertEqual(m["status"], "paused")
        self.assertIsNone(m["estimated_end"])
        self.assertIsNone(m["remaining_seconds"])
        self.assertEqual(m["conditional_seconds"], 5100)

    def test_five_minimum_not_enough_for_two_minute_gap(self):
        self.assertEqual(rhythm.estimate(result(quiet=360, gaps=[120] * 14))["status"], "paused")
        self.assertEqual(rhythm.estimate(result(quiet=359, gaps=[120] * 14))["status"], "active")

    def test_small_sample_not_estimated(self):
        m = rhythm.estimate(result(amounts=[100] * 4))
        self.assertEqual(m["status"], "insufficient")
        self.assertIsNone(m["conditional_seconds"])

    def test_same_second_bursts_not_estimated(self):
        self.assertEqual(rhythm.estimate(result(gaps=[0] * 14))["status"], "insufficient")

    def test_no_buybacks(self):
        r = result()
        r["evidence"] = []
        self.assertEqual(rhythm.estimate(r)["status"], "not_started")

    def test_more_spent_than_tax_no_false_zero_or_eta(self):
        m = rhythm.estimate(result(tax="100"))
        self.assertEqual(m["status"], "budget_mismatch")
        self.assertIsNone(m["conditional_seconds"])
        self.assertIsNone(m["estimated_end"])

    def test_pause_also_detected_with_unidentified_funding(self):
        m = rhythm.estimate(result(tax="100", quiet=360))
        self.assertEqual(m["status"], "paused")
        self.assertEqual(m["budget_status"], "mismatch")
        self.assertIsNone(m["conditional_seconds"])

    def test_zero_budget_is_conditional_not_confirmed_finish(self):
        m = rhythm.estimate(result(tax="1500"))
        self.assertEqual(m["status"], "budget_used")
        self.assertIsNone(m["estimated_end"])

    def test_long_break_requires_new_segment_samples(self):
        m = rhythm.estimate(result(amounts=[100] * 16, gaps=[60] * 14 + [3600]))
        self.assertEqual(m["status"], "insufficient")
        self.assertEqual(m["phase_samples"], 1)
        self.assertIsNone(m["remaining_seconds"])

    def test_new_segment_ignores_long_gap(self):
        m = rhythm.estimate(result(amounts=[100] * 20, gaps=[60] * 14 + [3600] + [120] * 4))
        self.assertEqual(m["status"], "active")
        self.assertEqual(m["median_interval_seconds"], 120)

    def test_duplicate_transactions_do_not_bias_cadence(self):
        r = result()
        r["evidence"].append(copy.deepcopy(r["evidence"][-1]))
        self.assertEqual(rhythm.estimate(r)["samples"], 15)


class ChangeTests(unittest.TestCase):
    def test_normal_jitter_not_alerted(self):
        r = result(amounts=[100, 115, 90, 110, 95] * 4, gaps=[60, 63, 57, 61, 59] * 3 + [60] * 4)
        self.assertEqual(rhythm.history_events(r), [])

    def test_single_amount_change_detected(self):
        events = rhythm.history_events(result(amounts=[100] * 10 + [200]))
        self.assertTrue(any(e["metric"] == "amount" for e in events))

    def test_sustained_30_percent_change_detected_once(self):
        events = [e for e in rhythm.history_events(result(amounts=[100] * 12 + [135] * 8)) if e["metric"] == "amount"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "持续节奏变化")

    def test_stable_new_regime_does_not_spam(self):
        events = [e for e in rhythm.history_events(result(amounts=[100] * 12 + [200] * 8)) if e["metric"] == "amount"]
        self.assertEqual(len(events), 1)

    def test_interval_change_detected(self):
        events = rhythm.history_events(result(gaps=[60] * 13 + [120]))
        self.assertTrue(any(e["metric"] == "gap" for e in events))


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = rhythm.RhythmStore(self.root)
        credentials = patch.object(rhythm, "feishu_credentials", return_value=("https://open.feishu.cn/open-apis/bot/v2/hook/test", ""))
        credentials.start()
        self.addCleanup(credentials.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_history_not_pushed_and_pause_only_once(self):
        r = result(amounts=[100] * 10 + [200], quiet=360)
        self.store.enable(r["project"])
        self.store.observe(r, notify=True)
        self.assertEqual(self.store.pending(), [])
        self.store.observe(r, notify=True)
        self.assertEqual(self.store.pending(), [])
        self.assertEqual(len([e for e in self.store.delivery_events(rhythm.project_key(r["project"])) if e["type"] == "疑似暂停"]), 1)

    def test_new_pause_durable_deduplicated_and_sent(self):
        baseline = result()
        self.store.enable(baseline["project"])
        self.store.observe(baseline, notify=True)
        paused = result(quiet=360)
        self.store.observe(paused, notify=True)
        self.store.observe(paused, notify=True)
        restored = rhythm.RhythmStore(self.root)
        self.assertEqual(len(restored.pending()), 1)
        with patch.object(rhythm, "send_feishu", return_value=True) as sender:
            rhythm.dispatch(restored)
            rhythm.dispatch(restored)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(restored.delivery_events(rhythm.project_key(baseline["project"]))[0]["delivery"], "已发送")

    def test_resume_recorded_and_related_changes_coalesced(self):
        baseline = result(quiet=360)
        self.store.enable(baseline["project"])
        self.store.observe(baseline)
        resumed = result(amounts=[100] * 16, gaps=[60] * 14 + [600])
        self.store.observe(resumed, notify=True)
        self.assertTrue(any(json_row["type"] == "回购恢复" for json_row in resumed["rhythm_events"]))
        with patch.object(rhythm, "send_feishu", return_value=True) as sender:
            rhythm.dispatch(self.store)
        self.assertEqual(sender.call_count, 1)
        self.assertIn("不保证回购执行或收益", sender.call_args.args[0])

    def test_disabling_prevents_delivery(self):
        baseline = result()
        self.store.enable(baseline["project"])
        self.store.observe(baseline)
        self.store.observe(result(quiet=360), notify=True)
        self.store.enable(baseline["project"], False)
        self.assertEqual(self.store.pending(), [])

    def test_failed_delivery_backoff_then_retries(self):
        baseline = result()
        self.store.enable(baseline["project"])
        self.store.observe(baseline)
        self.store.observe(result(quiet=360), notify=True)
        now = time.time()
        with patch.object(rhythm, "send_feishu", return_value=False):
            rhythm.dispatch(self.store)
        self.assertEqual(self.store.pending(), [])
        with patch.object(rhythm.time, "time", return_value=now + 121), patch.object(rhythm, "send_feishu", return_value=True) as sender:
            rhythm.dispatch(self.store)
            self.assertEqual(sender.call_count, 1)

    def test_missing_configuration_does_not_consume_retries(self):
        baseline = result()
        self.store.enable(baseline["project"])
        self.store.observe(baseline)
        self.store.observe(result(quiet=360), notify=True)
        with patch.object(rhythm, "feishu_credentials", return_value=("", "")), patch.object(rhythm, "send_feishu") as sender:
            rhythm.dispatch(self.store)
            sender.assert_not_called()
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(self.store.pending()[0]["attempts"], 0)


class FeishuTests(unittest.TestCase):
    @patch.object(rhythm, "feishu_credentials", return_value=("https://open.feishu.cn/open-apis/bot/v2/hook/test", "test-secret"))
    @patch.object(rhythm.requests, "post")
    def test_signature_and_success_checked(self, post, credentials):
        post.return_value = Mock(json=lambda: {"code": 0})
        with patch.object(rhythm.time, "time", return_value=12345):
            self.assertTrue(rhythm.send_feishu("Test notification"))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["timestamp"], "12345")
        expected = rhythm.base64.b64encode(rhythm.hmac.new(b"12345\ntest-secret", digestmod=rhythm.hashlib.sha256).digest()).decode()
        self.assertEqual(payload["sign"], expected)

    @patch.object(rhythm, "feishu_credentials", return_value=("https://open.feishu.cn/open-apis/bot/v2/hook/test", ""))
    @patch.object(rhythm.requests, "post")
    def test_http_success_but_robot_failure_not_success(self, post, credentials):
        post.return_value = Mock(json=lambda: {"code": 19021})
        self.assertFalse(rhythm.send_feishu("Test notification"))

    @patch.object(rhythm, "feishu_credentials", return_value=("https://open.feishu.cn/open-apis/bot/v2/hook/test", ""))
    @patch.object(rhythm.requests, "post")
    def test_malformed_robot_response_is_failure(self, post, credentials):
        post.return_value = Mock(json=lambda: [])
        self.assertFalse(rhythm.send_feishu("Test notification"))


if __name__ == "__main__":
    unittest.main()
