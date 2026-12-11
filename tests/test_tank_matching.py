"""Check externally approved roster matching and physical capacity reconciliation."""
from service.domain import tank_matching
from tests.test_domain_workflow import Workbench


class TankTests(Workbench):
    def setUp(self):
        super().setUp()
        self.catalog = {row["id"]: tank_matching.asset(row) for row in self.inventory["rows"][:-1]}
        self.rows = [tank_matching.measurement(row) for row in self.initial["measurements"]]
        self.query = tank_matching.query({key: self.steps[3]["data"][key] for key in tank_matching.REQUIRED})

    def test_assignment_respects_groups_and_independent_circuits(self):
        result = tank_matching.rank(self.catalog, self.rows, self.query, self.at)[0]
        self.assertEqual({row["circuit"] for row in result["placements"].values()}, {"line-a", "line-b"})
        self.assertEqual(result["placements"]["second-group"]["tank"], "tank-west-b")

    def test_implicit_open_state_is_insufficient(self):
        rows = [row for row in self.rows if row.get("circuit") != "line-a"]
        self.assertFalse(tank_matching.rank(self.catalog, rows, self.query, self.at))

    def test_one_circuit_cannot_service_two_distinct_groups(self):
        self.catalog["tank-west-b"]["circuit"] = "line-a"
        self.assertFalse(tank_matching.rank(self.catalog, self.rows, self.query, self.at))

    def test_booking_needs_full_occupancy_window(self):
        self.catalog["tank-west-b"]["bookable_until"] = self.query["placements"]["second-group"]["end_at"] - 1
        self.assertFalse(tank_matching.rank(self.catalog, self.rows, self.query, self.at))

    def test_closed_circuit_occupancy_residual_equals_measured_number(self):
        sample = [row | {"closed": True} if row.get("circuit") == "line-a" else row for row in self.rows]
        sample[0] |= {"occupied": 3, "cohort": "first-group"}
        fault = tank_matching.analyze(self.catalog, sample)[0]
        self.assertEqual((fault["rule"], fault["residual"]), ("closed_circuit_occupied", 3))

    def test_presence_blocks_open_circuit_without_changing_catalog(self):
        self.rows[0] |= {"occupied": 1, "cohort": "prior-arrival"}
        self.assertEqual(tank_matching.analyze(self.catalog, self.rows), [])
        self.assertFalse(tank_matching.rank(self.catalog, self.rows, self.query, self.at))
