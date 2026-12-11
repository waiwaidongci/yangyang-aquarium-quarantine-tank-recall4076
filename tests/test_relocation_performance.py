"""Lock in the curator-facing lookup latency over repeated queries.

The requirement states that with four water routes and two cohorts, the 95th-fastest
of 100 consecutive booking lookups must stay under 180 milliseconds.
"""
import time
import unittest

from tests.relocation_case import RelocationWorkbench


class LookupLatencyTests(RelocationWorkbench):
    LOOKUPS = 100
    LIMIT_MS = 180

    def setUp(self):
        super().setUp()
        self.seed()
        self.file_verified_counts()
        self.book()
        self.start()

    def test_repeated_booking_inspection_meets_the_latency_budget(self):
        timings = []
        for _ in range(self.LOOKUPS):
            start = time.perf_counter()
            self.dispatch("inspect-backup-booking", {"booking_id": self.booking})
            timings.append((time.perf_counter() - start) * 1000)
        timings.sort()
        percentile_95 = timings[int(self.LOOKUPS * 0.95) - 1]
        self.assertLess(percentile_95, self.LIMIT_MS)

    def test_repeated_pump_outcome_resolution_meets_the_latency_budget(self):
        timings = []
        for index in range(self.LOOKUPS):
            start = time.perf_counter()
            self.dispatch("record-pump-outcome", {
                "outcome_id": f"out-{index}", "shift_id": self.shift,
                "scenario": "stop-a", "reported_at": index})
            timings.append((time.perf_counter() - start) * 1000)
        timings.sort()
        percentile_95 = timings[int(self.LOOKUPS * 0.95) - 1]
        self.assertLess(percentile_95, self.LIMIT_MS)


if __name__ == "__main__":
    unittest.main()
