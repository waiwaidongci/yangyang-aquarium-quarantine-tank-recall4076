"""Corroborating count sheets, curator resolution and shift freeze validation."""
from service.errors import ServiceError
from tests.relocation_case import (
    ARRIVAL, COHORTS, FROZEN, RelocationWorkbench, SCENARIOS,
)


class CountSheetTests(RelocationWorkbench):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_two_identical_sheets_corroborate_one_count(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        first = self.sheet("round-1", "east-1", "red", 4)
        self.assertEqual(first["status"], "pending")
        second = self.sheet("round-2", "east-1", "red", 4)
        self.assertEqual(second["status"], "verified")
        self.assertEqual(len(second["sheets"]), 2)

    def test_mismatching_count_keeps_tank_disputed_until_curator_acts(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        self.sheet("round-1", "east-1", "red", 4)
        disputed = self.sheet("round-2", "east-1", "red", 8)
        self.assertEqual(disputed["status"], "disputed")
        with self.assertRaises(ServiceError) as blocked:
            self.freeze()
        self.assertEqual(blocked.exception.code, "count_unsettled")
        resolved = self.dispatch("resolve-count-dispute", {
            "shift_id": self.shift, "tank": "east-1", "cohort": "red", "count": 4,
            "note": "馆员核清为四尾"})
        self.assertEqual(resolved["status"], "resolved")
        # The curator's authoritative reading is what the ledger uses.
        self.sheet("round-1", "north-1", "blue", 3)
        self.sheet("round-2", "north-1", "blue", 3)
        frozen = self.freeze()
        east = next(row for row in frozen["ledger"]["tanks"] if row["tank"] == "east-1")
        self.assertEqual((east["cohort"], east["count"]), ("red", 4))

    def test_cohort_mismatch_is_also_a_dispute(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        self.sheet("round-1", "east-1", "red", 4)
        disputed = self.sheet("round-2", "east-1", "blue", 4)
        self.assertEqual(disputed["status"], "disputed")

    def test_same_round_cannot_file_two_different_sheets_for_one_tank(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        self.sheet("round-1", "east-1", "red", 4)
        with self.assertRaises(ServiceError) as failed:
            self.sheet("round-1", "east-1", "red", 5)
        self.assertEqual(failed.exception.code, "sheet_conflict")

    def test_repeated_sheet_is_idempotent(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        once = self.sheet("round-1", "east-1", "red", 4)
        again = self.sheet("round-1", "east-1", "red", 4)
        self.assertEqual(once, again)

    def test_freeze_requires_sheets_to_match_the_measured_frame(self):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        self.sheet("round-1", "east-1", "red", 4)
        self.sheet("round-2", "east-1", "red", 4)
        self.sheet("round-1", "north-1", "blue", 2)
        self.sheet("round-2", "north-1", "blue", 2)
        with self.assertRaises(ServiceError) as failed:
            self.freeze()
        self.assertEqual(failed.exception.code, "count_mismatch")

    def test_freeze_rejects_cohort_roster_that_does_not_match_ledger(self):
        self.file_verified_counts()
        bad = COHORTS + [{"cohort": "green", "approved_group": "green-school",
                          "zone": "east", "house_until": 1_700_010_000}]
        with self.assertRaises(ServiceError) as failed:
            self.freeze(cohorts=bad)
        self.assertEqual(failed.exception.code, "cohort_roster_mismatch")

    def test_freeze_rejects_scenario_without_counted_fish(self):
        self.file_verified_counts()
        scenarios = SCENARIOS + [{"scenario": "stop-ghost", "circuits": ["line-z"], "shift_count": 1}]
        with self.assertRaises(ServiceError) as failed:
            self.freeze(scenarios=scenarios)
        self.assertEqual(failed.exception.code, "scenario_without_fish")

    def test_sheets_after_freeze_are_rejected(self):
        self.file_verified_counts()
        self.freeze()
        with self.assertRaises(ServiceError) as failed:
            self.sheet("round-3", "east-1", "red", 4)
        self.assertEqual(failed.exception.code, "shift_locked")

    def test_arrival_deadline_must_come_after_freeze_and_before_housing_ends(self):
        self.file_verified_counts()
        with self.assertRaises(ServiceError) as failed:
            self.freeze(arrival_deadline=FROZEN - 1)
        self.assertEqual(failed.exception.status, 422)

    def test_only_one_shift_is_handled_at_a_time(self):
        self.dispatch("open-maintenance-shift",
                      {"shift_id": self.shift, "stream": self.stream})
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("open-maintenance-shift",
                          {"shift_id": "concurrent-shift", "stream": self.stream})
        self.assertEqual(failed.exception.code, "shift_in_progress")
        # Closing the prior shift allows a new one to open.
        self.dispatch("close-maintenance-shift", {"shift_id": self.shift})
        reopened = self.dispatch("open-maintenance-shift",
                                 {"shift_id": "next-shift", "stream": self.stream})
        self.assertEqual(reopened["status"], "open")

    def test_open_shift_is_replayable_and_bound_to_one_stream(self):
        once = self.dispatch("open-maintenance-shift",
                             {"shift_id": self.shift, "stream": self.stream})
        twice = self.dispatch("open-maintenance-shift",
                              {"shift_id": self.shift, "stream": self.stream})
        self.assertEqual(once, twice)
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("open-maintenance-shift",
                          {"shift_id": "other", "stream": "missing-stream"})
        self.assertEqual(failed.exception.code, "measurement_missing")
