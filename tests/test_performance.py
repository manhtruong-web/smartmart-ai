from __future__ import annotations

import unittest

from backend.app.performance import PerformanceMetrics


class PerformanceMetricsTests(unittest.TestCase):
    def test_snapshot_reports_average_and_percentiles(self) -> None:
        metrics = PerformanceMetrics()
        for duration in (1, 2, 3, 4):
            metrics.record("database.query", duration)

        self.assertEqual(
            metrics.snapshot()["database.query"],
            {
                "sample_count": 4,
                "average_ms": 2.5,
                "p50_ms": 2.5,
                "p95_ms": 4,
            },
        )


if __name__ == "__main__":
    unittest.main()
