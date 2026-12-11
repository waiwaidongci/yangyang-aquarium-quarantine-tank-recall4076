"""Domain rules that span several tanks on one occupied water route."""
from tests.relocation_case import (
    BLUE, BOOKABLE, FROZEN_PLUS, READY, RED, RelocationWorkbench,
)


class MultiTankRouteTests(RelocationWorkbench):
    def build(self):
        tanks = [
            {"id": "a1", "zone": "z", "circuit": "line-a", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 4, "cohort": "red"},
            {"id": "a2", "zone": "z", "circuit": "line-a", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 4, "cohort": "red"},
            {"id": "b1", "zone": "z", "circuit": "line-b", "approved_groups": [BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 3, "cohort": "blue"},
            {"id": "dst-a", "zone": "z", "circuit": "line-c", "approved_groups": [RED],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2},
            {"id": "dst-b", "zone": "z", "circuit": "line-d", "approved_groups": [BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2},
        ]
        self.seed(tanks=tanks)
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        for round_id in ("round-1", "round-2"):
            for tank, cohort, count in (("a1", "red", 4), ("a2", "red", 4), ("b1", "blue", 3)):
                self.sheet(round_id, tank, cohort, count)
        self.freeze(
            rent_budget=4, time_budget=20,
            scenarios=[{"scenario": "stop-a", "circuits": ["line-a"], "shift_count": 1},
                       {"scenario": "stop-b", "circuits": ["line-b"], "shift_count": 1}],
            cohorts=[{"cohort": "red", "approved_group": RED, "zone": "z",
                      "house_until": FROZEN_PLUS + 5000},
                     {"cohort": "blue", "approved_group": BLUE, "zone": "z",
                      "house_until": FROZEN_PLUS + 5000}])

    def test_two_tanks_same_route_consolidate_all_eight_fish_into_one_tank(self):
        self.build()
        travel = [
            {"from_tank": "a1", "to_tank": "dst-a", "minutes": 1},
            {"from_tank": "a2", "to_tank": "dst-a", "minutes": 1},
            {"from_tank": "b1", "to_tank": "dst-b", "minutes": 1},
        ]
        result = self.dispatch("book-backup-tanks", {
            "booking_id": self.booking, "shift_id": self.shift,
            "booked_at": FROZEN_PLUS, "travel_minutes": travel})
        move = result["arrangements"]["stop-a"]["moves"][0]
        self.assertEqual(move["fish"], 8)
        self.assertEqual(move["to_tank"], "dst-a")
        self.assertEqual([(leg["from_tank"], leg["fish"]) for leg in move["legs"]],
                         [("a1", 4), ("a2", 4)])
        # The red cohort still occupies a single destination route.
        self.assertEqual(result["arrangements"]["stop-a"]["circuits"], ["line-c"])

    def test_one_route_carries_only_one_cohort_at_freeze(self):
        # A second cohort on the same source route is rejected when freezing.
        tanks = [
            {"id": "a1", "zone": "z", "circuit": "line-a", "approved_groups": [RED, BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 4, "cohort": "red"},
            {"id": "a2", "zone": "z", "circuit": "line-a", "approved_groups": [RED, BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
             "occupied": 3, "cohort": "blue"},
            {"id": "dst-a", "zone": "z", "circuit": "line-c", "approved_groups": [RED, BLUE],
             "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2},
        ]
        self.seed(tanks=tanks)
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        for round_id in ("round-1", "round-2"):
            self.sheet(round_id, "a1", "red", 4)
            self.sheet(round_id, "a2", "blue", 3)
        from service.errors import ServiceError
        with self.assertRaises(ServiceError) as failed:
            self.freeze(
                scenarios=[{"scenario": "stop-a", "circuits": ["line-a"], "shift_count": 1}],
                cohorts=[{"cohort": "red", "approved_group": RED, "zone": "z",
                          "house_until": FROZEN_PLUS + 5000},
                         {"cohort": "blue", "approved_group": BLUE, "zone": "z",
                          "house_until": FROZEN_PLUS + 5000}])
        self.assertEqual(failed.exception.code, "circuit_cohort_conflict")
