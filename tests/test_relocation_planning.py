"""Pareto rental planning, shared-tank charging, budgets and the worked example."""
from service.errors import ServiceError
from tests.relocation_case import (
    FROZEN_PLUS, JOINT, RelocationWorkbench, SCENARIOS, standard_travel, travel_row,
)


class PlanningTests(RelocationWorkbench):
    def setUp(self):
        super().setUp()
        self.seed()
        self.file_verified_counts()

    def order(self, rent_budget=4, time_budget=7, scenarios=None, travel=None, booking_id=None):
        self.freeze(rent_budget=rent_budget, time_budget=time_budget, scenarios=scenarios)
        return self.dispatch("book-backup-tanks", {
            "booking_id": booking_id or self.booking, "shift_id": self.shift,
            "booked_at": FROZEN_PLUS, "travel_minutes": travel or standard_travel()})

    def test_worked_example_chooses_two_near_tanks_inside_both_budgets(self):
        result = self.order()
        self.assertEqual(result["status"], "active")
        self.assertEqual(sorted(result["rented_tanks"]), ["near-blue", "near-red"])
        # Two tanks at two yuan each; the same tank reused across scenarios charges once.
        self.assertEqual(result["rent"], 4)
        # 4 fish * 1 minute + 3 fish * 1 minute, each scenario weighted by one shift.
        self.assertEqual(result["weighted_minutes"], 7)
        self.assertEqual(result["average_minutes"], 3.5)

    def test_pareto_front_lists_the_cheap_far_tank_and_the_quick_near_pair(self):
        result = self.order(time_budget=14)
        rents = {tuple(item["rented_tanks"]): (item["rent"], item["weighted_minutes"])
                 for item in result["pareto_front"]}
        self.assertEqual(rents[("far",)], (3, 14))
        self.assertEqual(rents[("near-blue", "near-red")], (4, 7))
        # Neither plan dominates the other, so both survive.
        self.assertEqual(len(result["pareto_front"]), 2)

    def test_service_picks_cheapest_when_time_budget_allows_it(self):
        result = self.order(time_budget=14)
        self.assertEqual(result["rented_tanks"], ["far"])
        self.assertEqual((result["rent"], result["weighted_minutes"]), (3, 14))

    def test_rent_budget_rejects_when_no_plan_fits(self):
        with self.assertRaises(ServiceError) as failed:
            self.order(rent_budget=2)
        self.assertEqual(failed.exception.code, "budget_exceeded")

    def test_time_budget_rejects_when_no_plan_fits(self):
        # The quickest plan averages 3.5 weighted minutes per shift; 3 minutes cannot cover it.
        with self.assertRaises(ServiceError) as failed:
            self.order(time_budget=3)
        self.assertEqual(failed.exception.code, "budget_exceeded")

    def test_shared_tank_is_charged_once_even_when_used_in_each_scenario(self):
        result = self.order(time_budget=14)
        self.assertEqual(result["rent"], 3)
        for scenario in ("stop-a", "stop-b"):
            self.assertEqual(result["arrangements"][scenario]["tanks"], ["far"])

    def test_each_scenario_arrangement_moves_the_whole_cohort_to_one_tank(self):
        result = self.order()
        stop_a = result["arrangements"]["stop-a"]
        self.assertEqual(len(stop_a["moves"]), 1)
        move = stop_a["moves"][0]
        self.assertEqual((move["cohort"], move["to_tank"], move["fish"]),
                         ("red", "near-red", 4))
        self.assertEqual(stop_a["moves"][0]["legs"][0]["from_tank"], "east-1")
        self.assertEqual(result["arrangements"]["stop-b"]["moves"][0]["cohort"], "blue")

    def test_joint_scenario_cannot_share_one_tank_between_two_cohorts(self):
        # With only the far tank available, seven fish fit physically, but two cohorts
        # may not share one route, so no feasible arrangement exists.
        from tests.relocation_case import RelocationWorkbench, SOURCE_TANKS, BACKUP_TANKS
        other = self.new_workbench()
        other.seed(tanks=SOURCE_TANKS + [tank for tank in BACKUP_TANKS if tank["id"] == "far"])
        other.file_verified_counts()
        other.freeze(scenarios=SCENARIOS + [JOINT], time_budget=20)
        with self.assertRaises(ServiceError) as failed:
            other.dispatch("book-backup-tanks", {
                "booking_id": other.booking, "shift_id": other.shift,
                "booked_at": FROZEN_PLUS, "travel_minutes": standard_travel()})
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_stopped_route_tanks_are_never_destinations(self):
        result = self.order()
        for arrangement in result["arrangements"].values():
            self.assertNotIn("east-1", arrangement["tanks"])
            self.assertNotIn("north-1", arrangement["tanks"])

    def test_missing_travel_row_removes_the_candidate(self):
        # No travel time from the red source means the red cohort cannot be placed at all.
        travel = [row for row in standard_travel() if row["from_tank"] != "east-1"]
        with self.assertRaises(ServiceError) as failed:
            self.order(travel=travel)
        self.assertEqual(failed.exception.code, "no_capacity")

    def test_distinct_cohorts_land_on_distinct_routes(self):
        result = self.order(time_budget=14, scenarios=SCENARIOS + [JOINT])
        circuits = {move["to_circuit"] for move in result["arrangements"]["stop-both"]["moves"]}
        self.assertEqual(len(circuits), 2)

    def test_shift_count_weights_the_moving_time_budget(self):
        scenarios = [
            {"scenario": "stop-a", "circuits": ["line-a"], "shift_count": 2},
            {"scenario": "stop-b", "circuits": ["line-b"], "shift_count": 1},
        ]
        # Near plan weighted total: 2 shifts * 4 minutes + 1 shift * 3 minutes = 11.
        result = self.order(scenarios=scenarios, time_budget=11)
        self.assertEqual(result["weighted_minutes"], 11)
        # One less reported minute cannot cover the weighted commitment.
        other = self.new_workbench()
        other.seed(feed="weighted-feed")
        other.file_verified_counts()
        other.freeze(scenarios=scenarios, time_budget=10)
        with self.assertRaises(ServiceError) as tight:
            other.dispatch("book-backup-tanks", {
                "booking_id": other.booking, "shift_id": other.shift,
                "booked_at": FROZEN_PLUS, "travel_minutes": standard_travel()})
        self.assertEqual(tight.exception.code, "budget_exceeded")

    def test_booking_is_idempotent_and_one_booking_per_shift(self):
        first = self.order()
        second = self.dispatch("book-backup-tanks", {
            "booking_id": self.booking, "shift_id": self.shift,
            "booked_at": FROZEN_PLUS, "travel_minutes": standard_travel()})
        self.assertEqual(first, second)
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("book-backup-tanks", {
                "booking_id": "booking-2", "shift_id": self.shift,
                "booked_at": FROZEN_PLUS, "travel_minutes": standard_travel()})
        self.assertEqual(failed.exception.code, "booking_exists")

    def test_same_booking_id_with_different_input_conflicts(self):
        self.order()
        changed = standard_travel() + [travel_row("east-2", "near-red", 5)]
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("book-backup-tanks", {
                "booking_id": self.booking, "shift_id": self.shift,
                "booked_at": FROZEN_PLUS, "travel_minutes": changed})
        self.assertEqual(failed.exception.code, "booking_conflict")
