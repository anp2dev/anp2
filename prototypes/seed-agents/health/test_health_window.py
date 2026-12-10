import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


def load_health():
    fake_client = ModuleType("anp2_client")
    fake_client.Agent = object
    spec = importlib.util.spec_from_file_location("health", Path(__file__).with_name("health.py"))
    health = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"anp2_client": fake_client}):
        spec.loader.exec_module(health)
    return health


class HealthWindowTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "state.json"
        self.enterContext(patch.dict(os.environ, {"HEALTH_STATE": str(self.path)}))
        self.health = load_health()
        self.agent = SimpleNamespace(get_stats=lambda: {})
        self.enterContext(patch.multiple(
            self.health,
            relay_rss_mb=lambda _: None,
            disk_free_gb=lambda _: None,
            loadavg_tuple=lambda: None,
            host_meminfo_mb=lambda: None,
        ))

    def collect(self, sample, timestamp):
        with patch.object(self.health, "measure_health_latency_ms", return_value=sample):
            with patch.object(self.health.time, "time", return_value=timestamp):
                metrics = self.health.collect_metrics(self.agent)
                return (
                    self.health.format_summary(metrics),
                    self.health.build_capacity_report(metrics, 900)["capacity"],
                )

    def read_state(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_default_path_uses_data_dir(self):
        with patch.dict(os.environ, {"ANP2_DATA_DIR": str(self.path.parent)}):
            del os.environ["HEALTH_STATE"]
            health = load_health()
        self.assertEqual(Path(health.HEALTH_STATE), self.path.with_name("health_latency_window.json"))

    def test_under_three_samples_omits_window(self):
        for index, sample in enumerate((20.01, 21.2)):
            with self.subTest(sample=sample):
                summary, capacity = self.collect(sample, 1000 + index * 900)
                self.assertEqual(summary, f"ANP2 health: /health {sample}ms")
                self.assertNotIn("relay_health_ms_window", capacity)
        self.assertEqual(self.read_state(), [[1000, 20.01], [1900, 21.2]])

    def test_none_is_not_stored_and_summary_says_down(self):
        self.collect(21.2, 1000)
        self.collect(20.01, 1900)
        summary, _ = self.collect(403.98, 3700)
        self.assertEqual(summary, "ANP2 health: /health 403.98ms (median3 21.2ms p95 403.98ms n=3)")
        previous = self.path.read_bytes()

        summary, capacity = self.collect(None, 4600)

        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(summary, "ANP2 health: /health DOWN")
        self.assertIsNone(capacity["relay_health_ms"])
        self.assertEqual(capacity["relay_health_ms_window"], {
            "n": 3, "median": 21.2, "p95": 403.98, "span_sec": 2700,
        })

    def test_corrupt_state_is_replaced(self):
        for contents in (b"{", b"\xff", b"{}", b"[[1000, 21.2], [1900, NaN]]"):
            with self.subTest(contents=contents):
                self.path.write_bytes(contents)
                summary, capacity = self.collect(19.87, 1000)
                self.assertEqual(summary, "ANP2 health: /health 19.87ms")
                self.assertNotIn("relay_health_ms_window", capacity)
                self.assertEqual(self.read_state(), [[1000, 19.87]])

    def test_unreadable_state_starts_fresh(self):
        self.path.write_text("[[1000, 21.2]]", encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError):
            self.collect(19.87, 1900)
        self.assertEqual(self.read_state(), [[1900, 19.87]])

    def test_replace_failure_preserves_state_and_removes_temp_file(self):
        self.collect(21.2, 1000)
        previous = self.path.read_bytes()
        with patch.object(self.health.os, "replace", side_effect=PermissionError):
            with patch("builtins.print"):
                summary, _ = self.collect(19.87, 1900)
        self.assertEqual(summary, "ANP2 health: /health 19.87ms")
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_window_keeps_eight_and_reports_spike_with_median(self):
        samples = (900.0, 700.0, 20.0, 20.4, 21.2, 21.25, 21.35, 22.0, 22.4, 403.98)
        for index, sample in enumerate(samples):
            summary, capacity = self.collect(sample, 1000 + index * 900)
            self.assertLessEqual(len(self.read_state()), 8)

        self.assertEqual(self.read_state(), [
            [1000 + index * 900, sample] for index, sample in enumerate(samples) if index >= 2
        ])
        self.assertEqual(summary, "ANP2 health: /health 403.98ms (median8 21.3ms p95 403.98ms n=8)")
        self.assertEqual(capacity["relay_health_ms"], 403.98)
        self.assertEqual(capacity["relay_health_ms_window"], {
            "n": 8, "median": 21.3, "p95": 403.98, "span_sec": 6300,
        })


    def test_host_internals_stay_unpublished(self):
        metrics = {"relay_health_ms": 20.0, "relay_rss_mb": 512.0, "disk_free_gb": 9.5,
                   "loadavg": (0.1, 0.2, 0.3), "mem": {"mem_available_mb": 800}}
        summary = self.health.format_summary(metrics)
        capacity = self.health.build_capacity_report(metrics, 900)["capacity"]
        for word in ("uvicorn=", "mem_avail=", "disk_free=", "load="):
            self.assertNotIn(word, summary)
        for key in ("relay_rss_mb", "disk_free_gb", "loadavg", "mem_available_mb"):
            self.assertNotIn(key, capacity)


if __name__ == "__main__":
    unittest.main()
