"""Walk-in dispatch replanning, refunds, retries and late pump-stop outcomes."""
from service.errors import ServiceError
from tests.relocation_case import (
    FROZEN_PLUS, RelocationWorkbench, SCENARIOS, standard_travel,
)


class WalkInTests(RelocationWorkbench):
    def setUp(self):
        super().setUp()
        self.seed(include_spares=True)
        self.file_verified_counts()
        self.booking_result = self.book()
        self.start()
        self.signed_at = FROZEN_PLUS + 100

    def test_approved_walk_in_blocks_its_routes_and_replans(self):
        result = self.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-1", "shift_id": self.shift,
            "circuits": ["line-f"], "signed_at": self.signed_at})
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(result["plan_version"], 2)
        # The original booking id still resolves to the newest effective arrangement.
        inspected = self.dispatch("inspect-backup-booking", {"booking_id": self.booking})
        self.assertEqual(inspected["plan_version"], 2)
        self.assertEqual(inspected["history"][-1]["kind"], "walk-in")

    def test_retrying_a_dispatch_number_does_not_double_occupy_routes(self):
        payload = {"dispatch_no": "walk-1", "shift_id": self.shift,
                   "circuits": ["line-f"], "signed_at": self.signed_at}
        first = self.dispatch("sign-walk-in-dispatch", payload)
        second = self.dispatch("sign-walk-in-dispatch", payload)
        self.assertEqual(first, second)
        with self.app.storage.connection() as db:
            count = db.execute(
                "SELECT count(*) FROM walk_in_signoffs WHERE dispatch_no='walk-1'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_walk_in_cannot_take_a_route_that_houses_fish(self):
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("sign-walk-in-dispatch", {
                "dispatch_no": "walk-bad", "shift_id": self.shift,
                "circuits": ["line-a"], "signed_at": self.signed_at})
        self.assertEqual(failed.exception.code, "circuit_taken")

    def test_second_walk_in_sees_routes_taken_by_the_first(self):
        self.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-1", "shift_id": self.shift,
            "circuits": ["line-f"], "signed_at": self.signed_at})
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("sign-walk-in-dispatch", {
                "dispatch_no": "walk-2", "shift_id": self.shift,
                "circuits": ["line-f"], "signed_at": self.signed_at + 10})
        self.assertEqual(failed.exception.code, "circuit_taken")

    def test_when_no_replan_honors_both_budgets_the_dispatch_is_rejected(self):
        # Blocking every spare route leaves no empty backup tank, so the dispatch is
        # rejected and the duty team keeps following the previous arrangement.
        signoff = self.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-block", "shift_id": self.shift,
            "circuits": ["line-c", "line-d", "line-e", "line-f", "line-g"],
            "signed_at": self.signed_at})
        self.assertEqual(signoff["decision"], "rejected")
        self.assertEqual(signoff["reason"], "no_capacity")
        inspected = self.dispatch("inspect-backup-booking", {"booking_id": self.booking})
        self.assertEqual(inspected["plan_version"], 1)

    def test_refunded_tanks_are_listed_and_drop_out_of_the_rent(self):
        # The far route was never rented by the tight-budget opening plan, so blocking
        # it refunds nothing while the two near tanks keep covering both scenarios.
        result = self.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-far", "shift_id": self.shift,
            "circuits": ["line-e"], "signed_at": self.signed_at})
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(result["plan"]["refunded_tanks"], [])
        self.assertEqual(set(result["plan"]["rented_tanks"]), {"near-blue", "near-red"})

        # On a shift whose opening plan rents the shared far tank, taking its route
        # refunds the far rental and moves both cohorts onto the near tanks.
        other = self.new_workbench()
        other.seed()  # no spare tanks, so the far tank is the cheap choice
        other.file_verified_counts()
        other.book(time_budget=14)
        self.assertEqual(
            other.dispatch("inspect-backup-booking", {"booking_id": other.booking})["rented_tanks"],
            ["far"])
        other.start()
        moved = other.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-far-away", "shift_id": other.shift,
            "circuits": ["line-e"], "signed_at": self.signed_at})
        self.assertEqual(moved["decision"], "approved")
        self.assertEqual(moved["plan"]["refunded_tanks"], ["far"])
        self.assertNotIn("far", moved["plan"]["rented_tanks"])

    def test_walk_in_requires_an_active_shift(self):
        self.dispatch("close-maintenance-shift", {"shift_id": self.shift})
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("sign-walk-in-dispatch", {
                "dispatch_no": "walk-late", "shift_id": self.shift,
                "circuits": ["line-f"], "signed_at": self.signed_at})
        self.assertEqual(failed.exception.code, "shift_not_active")


class PumpOutcomeTests(RelocationWorkbench):
    def setUp(self):
        super().setUp()
        self.seed()
        self.file_verified_counts()
        self.book()
        self.start()

    def test_outcome_returns_the_current_effective_destination(self):
        result = self.dispatch("record-pump-outcome", {
            "outcome_id": "out-1", "shift_id": self.shift,
            "scenario": "stop-a", "reported_at": FROZEN_PLUS + 200})
        self.assertEqual(result["scenario"], "stop-a")
        self.assertEqual(result["plan_version"], 1)
        move = result["arrangement"]["moves"][0]
        self.assertEqual((move["cohort"], move["to_tank"], move["fish"]),
                         ("red", "near-red", 4))

    def test_outcome_unknown_scenario_is_rejected(self):
        with self.assertRaises(ServiceError) as failed:
            self.dispatch("record-pump-outcome", {
                "outcome_id": "out-bad", "shift_id": self.shift,
                "scenario": "stop-nowhere", "reported_at": FROZEN_PLUS + 200})
        self.assertEqual(failed.exception.code, "scenario_unknown")

    def test_outcome_tracks_the_latest_replan_after_a_walk_in(self):
        other = self.new_workbench()
        other.seed(include_spares=True)
        other.file_verified_counts()
        other.book()
        other.start()
        other.dispatch("sign-walk-in-dispatch", {
            "dispatch_no": "walk-1", "shift_id": other.shift,
            "circuits": ["line-f"], "signed_at": FROZEN_PLUS + 100})
        outcome = other.dispatch("record-pump-outcome", {
            "outcome_id": "out-1", "shift_id": other.shift,
            "scenario": "stop-a", "reported_at": FROZEN_PLUS + 200})
        self.assertEqual(outcome["plan_version"], 2)
        # The original opening plan remains inspectable in the version history.
        history = other.dispatch("inspect-backup-booking", {"booking_id": other.booking})["history"]
        self.assertEqual([row["version"] for row in history], [1, 2])

    def test_outcome_id_is_idempotent(self):
        payload = {"outcome_id": "out-1", "shift_id": self.shift,
                   "scenario": "stop-b", "reported_at": FROZEN_PLUS + 200}
        once = self.dispatch("record-pump-outcome", payload)
        twice = self.dispatch("record-pump-outcome", payload)
        self.assertEqual(once, twice)
