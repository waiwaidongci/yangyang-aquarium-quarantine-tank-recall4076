"""Backup tank eligibility: admission groups, zones, windows and stopped routes."""
from service.errors import ServiceError
from tests.relocation_case import (
    BLUE, BOOKABLE, FROZEN_PLUS, READY, RED, RelocationWorkbench,
)


class EligibilityTests(RelocationWorkbench):
    def _single_route_shift(self, destination):
        tanks = [
            {"id": "a1", "zone": "z", "circuit": "line-a", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 4, "cohort": "red"},
            destination,
        ]
        self.seed(tanks=tanks)
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        for round_id in ("round-1", "round-2"):
            self.sheet(round_id, "a1", "red", 4)
        self.freeze(
            scenarios=[{"scenario": "stop-a", "circuits": ["line-a"], "shift_count": 1}],
            cohorts=[{"cohort": "red", "approved_group": RED, "zone": "z",
                      "house_until": FROZEN_PLUS + 5000}])

    def _book(self):
        return self.dispatch("book-backup-tanks", {
            "booking_id": self.booking, "shift_id": self.shift, "booked_at": FROZEN_PLUS,
            "travel_minutes": [{"from_tank": "a1", "to_tank": "dst", "minutes": 1}]})

    def test_admission_group_must_include_the_cohort_group(self):
        self._single_route_shift(
            {"id": "dst", "zone": "z", "circuit": "line-c", "approved_groups": [BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2})
        with self.assertRaises(ServiceError) as failed:
            self._book()
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_zone_must_match_the_cohort_placement_zone(self):
        self._single_route_shift(
            {"id": "dst", "zone": "elsewhere", "circuit": "line-c", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2})
        with self.assertRaises(ServiceError) as failed:
            self._book()
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_tank_ready_after_the_arrival_deadline_is_excluded(self):
        self._single_route_shift(
            {"id": "dst", "zone": "z", "circuit": "line-c", "approved_groups": [RED],
             "space": 10, "ready_at": FROZEN_PLUS + 1000, "bookable_until": BOOKABLE,
             "view_cost": 2})
        with self.assertRaises(ServiceError) as failed:
            self._book()
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_tank_window_ending_before_housing_deadline_is_excluded(self):
        self._single_route_shift(
            {"id": "dst", "zone": "z", "circuit": "line-c", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": FROZEN_PLUS + 100,
             "view_cost": 2})
        with self.assertRaises(ServiceError) as failed:
            self._book()
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_tank_too_small_for_the_whole_cohort_is_excluded(self):
        self._single_route_shift(
            {"id": "dst", "zone": "z", "circuit": "line-c", "approved_groups": [RED],
             "space": 3, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2})
        with self.assertRaises(ServiceError) as failed:
            self._book()
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_eligible_tank_is_booked(self):
        self._single_route_shift(
            {"id": "dst", "zone": "z", "circuit": "line-c", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2})
        result = self._book()
        self.assertEqual(result["rented_tanks"], ["dst"])
