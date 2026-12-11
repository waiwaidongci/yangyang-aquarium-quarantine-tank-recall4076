"""Shared fixtures for pump-stop backup relocation tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure

BASE = 1_700_000_000
READY = BASE
BOOKABLE = BASE + 20_000
HOUSE_UNTIL = BASE + 10_000
ARRIVAL = BASE + 600
FROZEN = BASE + 100
FROZEN_PLUS = BASE + 150

RED = "red-school"
BLUE = "blue-school"

# Two occupied source routes, one cohort each, spread over several tanks.
SOURCE_TANKS = [
    {"id": "east-1", "zone": "shared", "circuit": "line-a", "approved_groups": [RED],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
     "occupied": 4, "cohort": "red"},
    {"id": "east-2", "zone": "shared", "circuit": "line-a", "approved_groups": [RED],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
     "occupied": 0, "cohort": "empty"},
    {"id": "north-1", "zone": "shared", "circuit": "line-b", "approved_groups": [BLUE],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 0,
     "occupied": 3, "cohort": "blue"},
]
# Empty backup tanks on their own open routes.
BACKUP_TANKS = [
    {"id": "far", "zone": "shared", "circuit": "line-e", "approved_groups": [RED, BLUE],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 3},
    {"id": "near-red", "zone": "shared", "circuit": "line-c", "approved_groups": [RED],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2},
    {"id": "near-blue", "zone": "shared", "circuit": "line-d", "approved_groups": [BLUE],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 2},
]
# A spare route with two empty tanks, used by walk-in customers.
SPARE_TANKS = [
    {"id": "spare-1", "zone": "shared", "circuit": "line-f", "approved_groups": [RED, BLUE],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 1},
    {"id": "spare-2", "zone": "shared", "circuit": "line-g", "approved_groups": [BLUE, RED],
     "space": 10, "ready_at": READY, "bookable_until": BOOKABLE, "view_cost": 1},
]

SCENARIOS = [
    {"scenario": "stop-a", "circuits": ["line-a"], "shift_count": 1},
    {"scenario": "stop-b", "circuits": ["line-b"], "shift_count": 1},
]
JOINT = {"scenario": "stop-both", "circuits": ["line-a", "line-b"], "shift_count": 1}

COHORTS = [
    {"cohort": "red", "approved_group": RED, "zone": "shared", "house_until": HOUSE_UNTIL},
    {"cohort": "blue", "approved_group": BLUE, "zone": "shared", "house_until": HOUSE_UNTIL},
]


def catalog_row(tank):
    return {key: tank[key] for key in
            ("id", "zone", "circuit", "approved_groups", "space", "ready_at", "bookable_until", "view_cost")}


def travel_row(source, target, minutes):
    return {"from_tank": source, "to_tank": target, "minutes": minutes}


def standard_travel(extra_minutes=0, spare_minutes=3):
    """One minute to a near tank, two minutes to the far tank, per fish."""
    rows = []
    far_minutes = 2 + extra_minutes
    for source, cohort in (("east-1", "red"), ("north-1", "blue")):
        rows.append(travel_row(source, "far", far_minutes))
    rows.append(travel_row("east-1", "near-red", 1))
    rows.append(travel_row("east-1", "spare-1", spare_minutes))
    rows.append(travel_row("north-1", "near-blue", 1))
    rows.append(travel_row("north-1", "spare-2", spare_minutes))
    return rows


class RelocationWorkbench(unittest.TestCase):
    stream = "round-stream"
    shift = "shift-1"
    booking = "booking-1"
    _serial = 0

    def setUp(self):
        self._directory = TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "relocation.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        RelocationWorkbench._serial += 1
        self.feed = f"shift-feed-{RelocationWorkbench._serial}"
        self.shift = f"shift-{RelocationWorkbench._serial}"
        self.booking = f"booking-{RelocationWorkbench._serial}"
        self.stream = f"round-stream-{RelocationWorkbench._serial}"

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def catalog(self, tanks):
        return [catalog_row(tank) for tank in tanks]

    def seed(self, tanks=None, feed=None, version=1, include_spares=False):
        default = SOURCE_TANKS + BACKUP_TANKS + (SPARE_TANKS if include_spares else [])
        tanks = tanks if tanks is not None else default
        feed = feed or self.feed
        self.dispatch("stage-aquarium-holding-inventory", {"feed": feed, "rows": self.catalog(tanks)})
        self.dispatch("publish-holding-capacity",
                      {"feed": feed, "expected_version": version - 1, "reason": "检修班目录"})
        measurements = []
        for index, tank in enumerate(tanks, 1):
            measurements.append({
                "event": f"m-{index}", "kind": "tank", "tank": tank["id"],
                "occupied": tank.get("occupied", 0),
                "cohort": tank.get("cohort", "empty")})
        circuits = sorted({tank["circuit"] for tank in tanks})
        for index, circuit in enumerate(circuits, 1):
            measurements.append({"event": f"c-{index}", "kind": "circuit",
                                 "circuit": circuit, "closed": False})
        self.dispatch("measure-aquarium-circuit-status", {
            "stream": self.stream, "inventory_version": version, "revision": 1,
            "observed_at": BASE - 100, "measurements": measurements})

    def sheet(self, round_id, tank, cohort, count):
        return self.dispatch("record-count-sheet", {
            "shift_id": self.shift, "round": round_id, "tank": tank,
            "cohort": cohort, "count": count})

    def file_verified_counts(self, extra=None):
        self.dispatch("open-maintenance-shift", {"shift_id": self.shift, "stream": self.stream})
        for tank, cohort, count in (("east-1", "red", 4), ("north-1", "blue", 3)):
            first = self.sheet("round-1", tank, cohort, count)
            second = self.sheet("round-2", tank, cohort, count)
            self.assertEqual(second["status"], "verified")
            self.assertEqual(first["status"], "pending")
        if extra:
            for row in extra:
                self.sheet(row[0], row[1], row[2], row[3])

    def freeze(self, rent_budget=4, time_budget=7, scenarios=None, cohorts=None,
               arrival_deadline=ARRIVAL):
        return self.dispatch("freeze-maintenance-shift", {
            "shift_id": self.shift, "scenarios": scenarios or SCENARIOS,
            "cohorts": cohorts or COHORTS, "rent_budget": rent_budget,
            "time_budget": time_budget, "frozen_at": FROZEN,
            "arrival_deadline": arrival_deadline})

    def book(self, travel=None, rent_budget=4, time_budget=7, scenarios=None, booking_id=None):
        self.freeze(rent_budget=rent_budget, time_budget=time_budget, scenarios=scenarios)
        return self.dispatch("book-backup-tanks", {
            "booking_id": booking_id or self.booking, "shift_id": self.shift,
            "booked_at": FROZEN + 50, "travel_minutes": travel or standard_travel()})

    def start(self):
        return self.dispatch("start-maintenance-shift",
                             {"shift_id": self.shift, "started_at": FROZEN + 200})

    def new_workbench(self):
        """Create a sibling workbench whose temporary directory is cleaned up too."""
        child = RelocationWorkbench()
        child.setUp()
        self.addCleanup(child._directory.cleanup)
        return child
