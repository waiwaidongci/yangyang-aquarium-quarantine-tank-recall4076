"""Reserve backup tanks for pump-stopped water routes during one maintenance shift.

The maintenance team announces, before opening a shift, every route outage that may
happen together ("scenario") and how many shift blocks each scenario occupies.
Duty staff first corroborate per-tank fish counts: two rounds in the same patrol each
hand in a sheet; identical tank/cohort/count sheets corroborate one another, while
mismatching sheets put the tank on hold until a curator resolves the dispute.

A frozen shift binds the count ledger, active catalog and measured frame.  Booking
rents empty tanks so that, for *every* scenario, every fish on a stopped route can be
moved: one cohort goes into one shared empty tank, distinct cohorts use distinct
routes, and stopped routes cannot receive fish.  A tank rented for several scenarios
is charged once.  A booking is only accepted when both the rent budget and the moving
time budget hold, and only when no alternative arrangement dominates it (cheaper at no
extra walking, or less walking at no extra rent).
"""
from collections import defaultdict
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs
from . import observations


# --------------------------------------------------------------------------- #
# Input limits
# --------------------------------------------------------------------------- #
MAX_SCENARIOS = 12
MAX_COHORTS = 8
MAX_TRAVEL_ROWS = 2000
MAX_FRONT = 20000
MAX_ASSIGNMENTS_PER_SCENARIO = 50000
MAX_RENT = 10**9
MAX_MINUTES = 10000


def _tags(value, name, cap=MAX_COHORTS):
    return inputs.tags(value, name, cap)


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_shifts (
            shift_id TEXT PRIMARY KEY,
            stream TEXT NOT NULL,
            status TEXT NOT NULL,
            inventory_version INTEGER NOT NULL REFERENCES feed_publications(version),
            revision INTEGER NOT NULL,
            frozen_at INTEGER NOT NULL,
            arrival_deadline INTEGER NOT NULL DEFAULT 0,
            scenarios TEXT NOT NULL,
            cohorts TEXT NOT NULL,
            total_shifts INTEGER NOT NULL,
            rent_budget INTEGER NOT NULL,
            time_budget INTEGER NOT NULL,
            ledger TEXT NOT NULL,
            digest TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS count_sheets (
            shift_id TEXT NOT NULL REFERENCES maintenance_shifts(shift_id),
            round TEXT NOT NULL,
            tank TEXT NOT NULL,
            cohort TEXT NOT NULL,
            count INTEGER NOT NULL,
            status TEXT NOT NULL,
            resolution_note TEXT,
            PRIMARY KEY(shift_id, round, tank)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS backup_bookings (
            booking_id TEXT PRIMARY KEY,
            shift_id TEXT NOT NULL UNIQUE REFERENCES maintenance_shifts(shift_id),
            stream TEXT NOT NULL,
            inventory_version INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            booked_at INTEGER NOT NULL,
            rent_budget INTEGER NOT NULL,
            time_budget INTEGER NOT NULL,
            total_shifts INTEGER NOT NULL,
            travel_minutes TEXT NOT NULL,
            digest TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS backup_plans (
            booking_id TEXT NOT NULL REFERENCES backup_bookings(booking_id),
            version INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT,
            rented_tanks TEXT NOT NULL,
            refunded_tanks TEXT NOT NULL DEFAULT '[]',
            rent INTEGER NOT NULL,
            weighted_minutes INTEGER NOT NULL,
            arrangements TEXT NOT NULL,
            summary TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(booking_id, version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS walk_in_signoffs (
            dispatch_no TEXT PRIMARY KEY,
            shift_id TEXT NOT NULL REFERENCES maintenance_shifts(shift_id),
            booking_id TEXT NOT NULL REFERENCES backup_bookings(booking_id),
            circuits TEXT NOT NULL,
            signed_at INTEGER NOT NULL,
            decision TEXT NOT NULL,
            plan_version INTEGER
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pump_outcomes (
            outcome_id TEXT PRIMARY KEY,
            shift_id TEXT NOT NULL REFERENCES maintenance_shifts(shift_id),
            booking_id TEXT NOT NULL REFERENCES backup_bookings(booking_id),
            scenario TEXT NOT NULL,
            reported_at INTEGER NOT NULL,
            plan_version INTEGER NOT NULL,
            arrangement TEXT NOT NULL
        )
    """)


# --------------------------------------------------------------------------- #
# Load helpers
# --------------------------------------------------------------------------- #
def _shift(db, shift_id):
    row = db.execute("SELECT * FROM maintenance_shifts WHERE shift_id=?", (shift_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_unknown", "Open a maintenance shift before this request")
    return row


def _booking(db, booking_id):
    row = db.execute("SELECT * FROM backup_bookings WHERE booking_id=?", (booking_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "booking_unknown", "No backup booking with this identifier")
    return row


def _latest_plan(db, booking_id):
    row = db.execute("SELECT * FROM backup_plans WHERE booking_id=? ORDER BY version DESC LIMIT 1",
                     (booking_id,)).fetchone()
    if row is None:
        raise ServiceError(409, "plan_missing", "The booking has no stored arrangement")
    return row


def _catalog_for(db, version):
    feed = db.execute("SELECT label FROM feed_publications WHERE version=?", (version,)).fetchone()
    if feed is None:
        raise ServiceError(409, "inventory_moved", "The catalog version referenced by the shift is gone")
    return {item["id"]: item for item in inputs.rows(db, feed["label"])}


# --------------------------------------------------------------------------- #
# Shift lifecycle and count sheets
# --------------------------------------------------------------------------- #
def open_shift(db, data):
    inputs.fields(data, ("shift_id", "stream"))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    stream = inputs.token(data["stream"], "stream")
    existing = db.execute("SELECT shift_id, status FROM maintenance_shifts WHERE shift_id=?",
                          (shift_id,)).fetchone()
    if existing:
        if existing["status"] == "closed":
            raise ServiceError(409, "shift_closed", "This shift identifier belongs to a finished shift")
        return {"shift_id": shift_id, "status": existing["status"], "sheets": _sheet_overview(db, shift_id)}
    frame = observations.load(db, stream)
    if frame is None:
        raise ServiceError(409, "measurement_missing", "Supply a measured frame before opening a shift")
    active = inputs.active(db)
    if frame.inventory_version != active["version"]:
        raise ServiceError(409, "inventory_moved", "Record a frame against the active inventory version")
    # Only one maintenance shift is handled at a time; close the prior shift first.
    open_shift_row = db.execute(
        "SELECT shift_id FROM maintenance_shifts WHERE status!='closed' LIMIT 1").fetchone()
    if open_shift_row:
        raise ServiceError(409, "shift_in_progress",
                           f"Close shift {open_shift_row['shift_id']} before opening another")
    db.execute("""
        INSERT INTO maintenance_shifts(shift_id, stream, status, inventory_version, revision, frozen_at,
            arrival_deadline, scenarios, cohorts, total_shifts, rent_budget, time_budget, ledger, digest)
        VALUES (?, ?, 'open', ?, ?, 0, 0, '[]', '[]', 0, 0, 0, '[]', '')
    """, (shift_id, stream, active["version"], frame.revision))
    return {"shift_id": shift_id, "status": "open", "sheets": []}


def record_count_sheet(db, data):
    inputs.fields(data, ("shift_id", "round", "tank", "cohort", "count"))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    round_id = inputs.token(data["round"], "round")
    tank = inputs.token(data["tank"], "tank")
    cohort = inputs.token(data["cohort"], "cohort")
    count = inputs.number(data["count"], "count", 0, 500)
    if (cohort == "empty") != (count == 0):
        raise ValueError("An empty cohort requires zero counted fish")
    shift = _shift(db, shift_id)
    if shift["status"] != "open":
        raise ServiceError(409, "shift_locked", "Count sheets are accepted only before the shift freezes")
    previous = db.execute("SELECT * FROM count_sheets WHERE shift_id=? AND round=? AND tank=?",
                          (shift_id, round_id, tank)).fetchone()
    if previous:
        if (previous["cohort"], previous["count"]) != (cohort, count):
            raise ServiceError(409, "sheet_conflict", "This round already filed a different sheet for the tank")
        return _sheet_status(db, shift_id, tank)
    db.execute("INSERT INTO count_sheets VALUES (?, ?, ?, ?, ?, 'filed', NULL)",
               (shift_id, round_id, tank, cohort, count))
    return _sheet_status(db, shift_id, tank)


def _sheets_for(db, shift_id, tank):
    return [dict(row) for row in db.execute(
        "SELECT * FROM count_sheets WHERE shift_id=? AND tank=? ORDER BY round", (shift_id, tank))]


def _sheet_status(db, shift_id, tank):
    sheets = _sheets_for(db, shift_id, tank)
    if any(row["status"] == "resolved" for row in sheets):
        status = "resolved"
    else:
        signatures = {(row["cohort"], row["count"]) for row in sheets}
        # Two rounds filing the same tank/cohort/count corroborate one another.
        status = "verified" if len(signatures) == 1 and len(sheets) >= 2 else (
            "disputed" if len(signatures) > 1 else "pending")
    return {"shift_id": shift_id, "tank": tank, "status": status,
            "sheets": [{"round": row["round"], "cohort": row["cohort"], "count": row["count"],
                        "status": row["status"]} for row in sheets]}


def _sheet_overview(db, shift_id):
    tanks = [row[0] for row in db.execute(
        "SELECT DISTINCT tank FROM count_sheets WHERE shift_id=? ORDER BY tank", (shift_id,))]
    return [_sheet_status(db, shift_id, tank) for tank in tanks]


def resolve_count_dispute(db, data):
    inputs.fields(data, ("shift_id", "tank", "cohort", "count", "note"))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    tank = inputs.token(data["tank"], "tank")
    cohort = inputs.token(data["cohort"], "cohort")
    count = inputs.number(data["count"], "count", 0, 500)
    note = inputs.text(data["note"], "note", 180)
    if (cohort == "empty") != (count == 0):
        raise ValueError("An empty cohort requires zero counted fish")
    shift = _shift(db, shift_id)
    if shift["status"] != "open":
        raise ServiceError(409, "shift_locked", "Disputes are settled only before the shift freezes")
    sheets = _sheets_for(db, shift_id, tank)
    if not sheets:
        raise ServiceError(404, "sheet_unknown", "No count sheet exists for this tank")
    db.execute("UPDATE count_sheets SET status='resolved', resolution_note=? WHERE shift_id=? AND tank=?",
               (note, shift_id, tank))
    # The curator's authoritative reading replaces the disputed rounds.
    db.execute("""
        INSERT INTO count_sheets(shift_id, round, tank, cohort, count, status, resolution_note)
        VALUES (?, 'curator', ?, ?, ?, 'resolved', ?)
        ON CONFLICT(shift_id, round, tank) DO UPDATE SET cohort=excluded.cohort, count=excluded.count,
            status='resolved', resolution_note=excluded.resolution_note
    """, (shift_id, tank, cohort, count, note))
    return _sheet_status(db, shift_id, tank)


def inspect_counts(db, data):
    inputs.fields(data, ("shift_id",), ("tank",))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    _shift(db, shift_id)
    if "tank" in data:
        return _sheet_status(db, shift_id, inputs.token(data["tank"], "tank"))
    return {"shift_id": shift_id, "sheets": _sheet_overview(db, shift_id)}


# --------------------------------------------------------------------------- #
# Freeze: validate ledger against catalog and measured frame
# --------------------------------------------------------------------------- #
def _parse_scenarios(data):
    raw = data["scenarios"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SCENARIOS:
        raise ValueError(f"scenarios must list 1–{MAX_SCENARIOS} outage patterns")
    scenarios, seen = [], set()
    total = 0
    for row in raw:
        inputs.fields(row, ("scenario", "circuits", "shift_count"))
        name = inputs.token(row["scenario"], "scenario")
        if name in seen:
            raise ValueError("Scenario identifiers must be distinct")
        seen.add(name)
        circuits = _tags(row["circuits"], "circuits", 8)
        shift_count = inputs.number(row["shift_count"], "shift_count", 1, 100)
        scenarios.append({"scenario": name, "circuits": circuits, "shift_count": shift_count})
        total += shift_count
    if not scenarios:
        raise ValueError("At least one outage scenario is required")
    return scenarios, total


def _parse_cohorts(data):
    raw = data["cohorts"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_COHORTS:
        raise ValueError(f"cohorts must list 1–{MAX_COHORTS} entries")
    cohorts, seen = {}, set()
    for row in raw:
        inputs.fields(row, ("cohort", "approved_group", "zone", "house_until"))
        name = inputs.token(row["cohort"], "cohort")
        if name in seen or name == "empty":
            raise ValueError("Cohort identifiers must be distinct and nonempty")
        seen.add(name)
        cohorts[name] = {"cohort": name,
                         "approved_group": inputs.token(row["approved_group"], "approved_group").lower(),
                         "zone": inputs.token(row["zone"], "zone"),
                         "house_until": inputs.timestamp(row["house_until"], "house_until")}
    return cohorts


def freeze_shift(db, data):
    inputs.fields(data, ("shift_id", "scenarios", "cohorts", "rent_budget", "time_budget",
                         "frozen_at", "arrival_deadline"))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    shift = _shift(db, shift_id)
    if shift["status"] != "open":
        raise ServiceError(409, "shift_locked", "This shift is already frozen or closed")
    scenarios, total_shifts = _parse_scenarios(data)
    cohorts = _parse_cohorts(data)
    rent_budget = inputs.number(data["rent_budget"], "rent_budget", 0, MAX_RENT)
    time_budget = inputs.number(data["time_budget"], "time_budget", 0, MAX_MINUTES)
    frozen_at = inputs.timestamp(data["frozen_at"], "frozen_at")
    arrival_deadline = inputs.timestamp(data["arrival_deadline"], "arrival_deadline")
    if arrival_deadline < frozen_at:
        raise ValueError("arrival_deadline cannot precede frozen_at")
    for info in cohorts.values():
        if info["house_until"] <= arrival_deadline:
            raise ValueError("Each cohort must stay housed past the latest arrival time")

    frame = observations.load(db, shift["stream"], shift["revision"])
    catalog = _catalog_for(db, shift["inventory_version"])
    tank_status = {row["tank"]: row for row in frame.rows if row["kind"] == "tank"}

    # Build the authoritative ledger from verified or curator-resolved sheets.
    ledger, blocked = {}, []
    for entry in _sheet_overview(db, shift_id):
        if entry["status"] not in ("verified", "resolved"):
            blocked.append(entry["tank"])
            continue
        if entry["status"] == "resolved":
            row = next(item for item in entry["sheets"] if item["round"] == "curator")
        else:
            row = entry["sheets"][0]
        if row["count"] == 0:
            continue
        ledger[entry["tank"]] = {"tank": entry["tank"], "cohort": row["cohort"], "count": row["count"]}
    if blocked:
        raise ServiceError(409, "count_unsettled",
                           "These tanks still need corroboration or curator review: " + ",".join(sorted(blocked)))
    if not ledger:
        raise ServiceError(422, "ledger_empty", "Freeze at least one occupied tank counted in the ledger")

    # Every ledger tank must be a known occupied tank matching the measured frame.
    circuit_cohorts = defaultdict(set)
    circuit_tanks = defaultdict(list)
    for tank_id, entry in sorted(ledger.items()):
        asset = catalog.get(tank_id)
        if asset is None:
            raise ServiceError(422, "unknown_tank", f"Counted tank {tank_id} is not in the active catalog")
        measured = tank_status.get(tank_id)
        if measured is None or measured["occupied"] != entry["count"] or measured["cohort"] != entry["cohort"]:
            raise ServiceError(409, "count_mismatch",
                               f"Ledger for {tank_id} does not match the measured frame")
        circuit = asset["circuit"]
        circuit_cohorts[circuit].add(entry["cohort"])
        circuit_tanks[circuit].append(tank_id)
    for circuit, names in sorted(circuit_cohorts.items()):
        if len(names) > 1:
            raise ServiceError(422, "circuit_cohort_conflict",
                               f"Circuit {circuit} carries more than one cohort: {sorted(names)}")

    stopped_circuits = {circuit for item in scenarios for circuit in item["circuits"]}
    unknown_circuits = sorted(stopped_circuits - set(circuit_cohorts))
    if unknown_circuits:
        raise ServiceError(422, "scenario_without_fish",
                           "Scenarios name routes without a counted cohort: " + ",".join(unknown_circuits))
    ledger_cohorts = {entry["cohort"] for entry in ledger.values()}
    missing = sorted(ledger_cohorts - set(cohorts))
    extra = sorted(set(cohorts) - ledger_cohorts)
    if missing or extra:
        raise ServiceError(422, "cohort_roster_mismatch",
                           f"Unannounced cohorts {missing}; cohorts without fish {extra}")

    frozen = {
        "tanks": [entry | {"circuit": catalog[entry["tank"]]["circuit"]}
                  for entry in (ledger[tank] for tank in sorted(ledger))],
        "circuits": {circuit: {"cohort": next(iter(circuit_cohorts[circuit])),
                               "tanks": sorted(circuit_tanks[circuit])}
                     for circuit in sorted(circuit_cohorts)},
    }
    digest = payload_hash((scenarios, cohorts, frozen))
    db.execute("""
        UPDATE maintenance_shifts SET status='frozen', scenarios=?, cohorts=?, total_shifts=?,
            rent_budget=?, time_budget=?, frozen_at=?, arrival_deadline=?, ledger=?, digest=? WHERE shift_id=?
    """, (encode(scenarios), encode(cohorts), total_shifts, rent_budget, time_budget, frozen_at,
          arrival_deadline, encode(frozen), digest, shift_id))
    return {"shift_id": shift_id, "status": "frozen", "scenarios": scenarios, "cohorts": list(cohorts.values()),
            "total_shifts": total_shifts, "rent_budget": rent_budget, "time_budget": time_budget,
            "frozen_at": frozen_at, "arrival_deadline": arrival_deadline,
            "ledger": frozen, "digest": digest}


def inspect_shift(db, data):
    inputs.fields(data, ("shift_id",))
    shift = _shift(db, inputs.token(data["shift_id"], "shift_id"))
    return _public_shift(shift) | {"sheets": _sheet_overview(db, shift["shift_id"])}


def _public_shift(shift):
    return {"shift_id": shift["shift_id"], "stream": shift["stream"], "status": shift["status"],
            "inventory_version": shift["inventory_version"], "revision": shift["revision"],
            "frozen_at": shift["frozen_at"], "arrival_deadline": shift["arrival_deadline"],
            "scenarios": json.loads(shift["scenarios"]),
            "cohorts": json.loads(shift["cohorts"]), "total_shifts": shift["total_shifts"],
            "rent_budget": shift["rent_budget"], "time_budget": shift["time_budget"],
            "ledger": json.loads(shift["ledger"]), "digest": shift["digest"]}


def start_shift(db, data):
    inputs.fields(data, ("shift_id", "started_at"))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    started_at = inputs.timestamp(data["started_at"], "started_at")
    shift = _shift(db, shift_id)
    if shift["status"] == "open":
        raise ServiceError(409, "shift_not_frozen", "Freeze the shift roster before opening work")
    if shift["status"] == "closed":
        raise ServiceError(409, "shift_closed", "This shift has already finished")
    if shift["status"] == "frozen":
        db.execute("UPDATE maintenance_shifts SET status='active' WHERE shift_id=?", (shift_id,))
    return _public_shift(_shift(db, shift_id)) | {"started_at": started_at}


def close_shift(db, data):
    inputs.fields(data, ("shift_id",))
    shift_id = inputs.token(data["shift_id"], "shift_id")
    shift = _shift(db, shift_id)
    db.execute("UPDATE maintenance_shifts SET status='closed' WHERE shift_id=?", (shift_id,))
    return _public_shift(_shift(db, shift_id))


# --------------------------------------------------------------------------- #
# Pure planning: eligibility, scenario assignments and Pareto-optimal rental
# --------------------------------------------------------------------------- #
def _parse_travel(data):
    raw = data["travel_minutes"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_TRAVEL_ROWS:
        raise ValueError(f"travel_minutes must list 1–{MAX_TRAVEL_ROWS} rows")
    rows, seen = [], set()
    for value in raw:
        inputs.fields(value, ("from_tank", "to_tank", "minutes"))
        source = inputs.token(value["from_tank"], "from_tank")
        target = inputs.token(value["to_tank"], "to_tank")
        amount = inputs.number(value["minutes"], "minutes", 0, MAX_MINUTES)
        key = (source, target)
        if key in seen:
            raise ValueError(f"Duplicate travel row {source}->{target}")
        seen.add(key)
        rows.append({"from_tank": source, "to_tank": target, "minutes": amount})
    rows.sort(key=lambda item: (item["from_tank"], item["to_tank"]))
    return rows


def _travel_index(rows):
    return {(item["from_tank"], item["to_tank"]): item["minutes"] for item in rows}


def eligible_tanks(catalog, frame_rows, stopped_circuits, cohort_info, arrival_deadline):
    """Empty, reachable tanks that can host a cohort and are never on a stopped route."""
    status = {row["tank"]: row for row in frame_rows if row["kind"] == "tank"}
    controls = {row["circuit"]: row["closed"] for row in frame_rows if row["kind"] == "circuit"}
    usable = []
    for tank in catalog.values():
        circuit = tank["circuit"]
        if circuit in stopped_circuits:
            continue  # A stopped route cannot receive fish.
        if controls.get(circuit) is not False:
            continue  # Only explicitly open routes may host backup tanks.
        measured = status.get(tank["id"])
        if measured is None or measured["occupied"] != 0 or measured["cohort"] != "empty":
            continue
        # The tank must be ready before the latest arrival written on the shift roster
        # and stay bookable through the cohort's housing deadline.
        if tank["ready_at"] > arrival_deadline:
            continue
        if tank["bookable_until"] < cohort_info["house_until"]:
            continue
        if tank["zone"] != cohort_info["zone"]:
            continue
        if cohort_info["approved_group"] not in tank["approved_groups"]:
            continue
        usable.append(tank)
    return usable


def _cohort_size(ledger, cohort):
    return sum(entry["count"] for entry in ledger["tanks"] if entry["cohort"] == cohort)


def scenario_assignments(catalog, frame_rows, scenario, cohorts, ledger, travel, arrival_deadline):
    """All feasible per-scenario choices: one tank per affected cohort, distinct routes."""
    affected = sorted({ledger_circuit_cohort(ledger, circuit) for circuit in scenario["circuits"]})
    options = {}
    for cohort in affected:
        info = cohorts[cohort]
        size = _cohort_size(ledger, cohort)
        candidates = []
        for tank in eligible_tanks(catalog, frame_rows, set(scenario["circuits"]), info, arrival_deadline):
            if tank["space"] < size:
                continue
            legs = []
            missing = False
            for entry in ledger["tanks"]:
                if entry["cohort"] != cohort:
                    continue
                key = (entry["tank"], tank["id"])
                if key not in travel:
                    missing = True
                    break
                legs.append((entry["tank"], travel[key], entry["count"]))
            if missing:
                continue
            # Moving the whole cohort means moving every fish; report the longest leg and
            # the total fish-minutes carried by the moving team.
            total = sum(leg_minutes * count for _, leg_minutes, count in legs)
            longest = max(leg_minutes for _, leg_minutes, _ in legs)
            candidates.append({"tank": tank["id"], "circuit": tank["circuit"], "rent": tank["view_cost"],
                               "minutes": total, "longest_leg": longest, "legs": legs})
        if not candidates:
            return [], affected
        options[cohort] = candidates

    assignments = []

    def build(offset, chosen, used_circuits):
        if len(assignments) >= MAX_ASSIGNMENTS_PER_SCENARIO:
            raise ServiceError(422, "search_too_large", "Too many feasible backup combinations; narrow the catalog")
        if offset == len(affected):
            weighted = sum(item["minutes"] for item in chosen.values())
            longest = max(item["longest_leg"] for item in chosen.values())
            assignments.append({
                "cohorts": dict(chosen),
                "tanks": sorted(item["tank"] for item in chosen.values()),
                "circuits": sorted(item["circuit"] for item in chosen.values()),
                "weighted_minutes": weighted,
                "longest_leg": longest,
            })
            return
        cohort = affected[offset]
        for candidate in options[cohort]:
            if candidate["circuit"] in used_circuits:
                continue
            chosen[cohort] = candidate
            build(offset + 1, chosen, used_circuits | {candidate["circuit"]})
            del chosen[cohort]

    build(0, {}, set())
    assignments.sort(key=lambda item: (item["weighted_minutes"], item["tanks"]))
    return assignments, affected


def ledger_circuit_cohort(ledger, circuit):
    return ledger["circuits"][circuit]["cohort"]


def plan_backup(catalog, frame_rows, scenarios, cohorts, ledger, travel_rows, arrival_deadline):
    """Return the Pareto-optimal rental plans covering every scenario."""
    travel = _travel_index(travel_rows)
    prepared = []
    blocked = []
    for scenario in scenarios:
        assignments, affected = scenario_assignments(
            catalog, frame_rows, scenario, cohorts, ledger, travel, arrival_deadline)
        if not assignments:
            blocked.append(scenario["scenario"])
        prepared.append((scenario, assignments, affected))
    if blocked:
        raise ServiceError(409, "no_capacity",
                           "No feasible backup arrangement for scenarios: " + ",".join(sorted(blocked)))

    # DP over scenarios. Each state remembers rented tanks, the per-scenario choices and
    # the accumulated rent/weighted-minutes. Dominated states are pruned at each step.
    front = [{"rented": frozenset(), "rent": 0, "weighted": 0,
              "arrangements": {}, "tank_rent": {}}]
    for scenario, assignments, _affected in prepared:
        weight = scenario["shift_count"]
        candidates = []
        for state in front:
            for assignment in assignments:
                tanks = frozenset(assignment["tanks"])
                added = tanks - state["rented"]
                tank_rent = dict(state["tank_rent"])
                extra_rent = 0
                for tank in assignment["tanks"]:
                    rent = next(item["rent"] for item in assignment["cohorts"].values() if item["tank"] == tank)
                    if tank not in tank_rent:
                        tank_rent[tank] = rent
                        extra_rent += rent
                candidates.append({
                    "rented": state["rented"] | tanks,
                    "rent": state["rent"] + extra_rent,
                    "weighted": state["weighted"] + assignment["weighted_minutes"] * weight,
                    "arrangements": {**state["arrangements"], scenario["scenario"]: assignment},
                    "tank_rent": tank_rent,
                })
        front = _pareto(candidates)
        if len(front) > MAX_FRONT:
            raise ServiceError(422, "search_too_large", "Pareto front exceeded the supported catalog size")
    return _finalize(front, scenarios)


def _pareto(states):
    """Prune intermediate DP states safely.

    A tank already rented is free to reuse in a later scenario, so walking time alone
    cannot decide dominance mid-search. State X replaces state Y when X accumulates no
    more weighted walking time and X rents a subset of Y's tanks: every tank Y could
    reuse for free, X can reuse too, while X paid for no tank Y avoided. With equal
    walking time the smaller rental strictly dominates; Y only survives when it walks
    strictly less, which may justify its extra tank.
    """
    ordered = sorted(states, key=lambda item: (item["rent"], item["weighted"],
                                               sorted(item["rented"])))
    kept = []
    for item in ordered:
        duplicate = next((other for other in kept
                          if other["rented"] == item["rented"]
                          and other["weighted"] == item["weighted"]), None)
        if duplicate is not None:
            continue
        if any(other["weighted"] <= item["weighted"] and other["rented"] <= item["rented"]
               and (other["weighted"], other["rented"]) != (item["weighted"], item["rented"])
               for other in ordered):
            continue
        kept.append(item)
    return kept


def _two_dimensional_front(plans):
    """Final presentation filter: the curator's stated rent-vs-walking dominance."""
    kept = []
    for plan in plans:
        dominated = any(
            other["rent"] <= plan["rent"] and other["weighted_minutes"] <= plan["weighted_minutes"]
            and (other["rent"] < plan["rent"] or other["weighted_minutes"] < plan["weighted_minutes"])
            for other in plans)
        if dominated:
            continue
        if not any(other["rented_tanks"] == plan["rented_tanks"] for other in kept):
            kept.append(plan)
    kept.sort(key=lambda plan: (plan["rent"], plan["weighted_minutes"], _signature(plan)))
    return kept


def _signature(plan):
    return "+".join(sorted(plan["rented_tanks"]))


def _finalize(front, scenarios):
    plans = []
    for state in front:
        arrangements = {}
        for scenario in scenarios:
            assignment = state["arrangements"][scenario["scenario"]]
            arrangements[scenario["scenario"]] = {
                "moves": [{"cohort": cohort, "to_tank": detail["tank"], "to_circuit": detail["circuit"],
                           "fish": _count_for(assignment, cohort),
                           "legs": [{"from_tank": source, "minutes": leg_minutes, "fish": count}
                                    for source, leg_minutes, count in detail["legs"]]}
                          for cohort, detail in sorted(assignment["cohorts"].items())],
                "tanks": assignment["tanks"],
                "circuits": assignment["circuits"],
                "scenario_minutes": assignment["weighted_minutes"],
                "longest_leg": assignment["longest_leg"],
            }
        plans.append({
            "rented_tanks": sorted(state["rented"]),
            "rent": state["rent"],
            "weighted_minutes": state["weighted"],
            "arrangements": arrangements,
            "tank_rent": dict(sorted(state["tank_rent"].items())),
        })
    return _two_dimensional_front(plans)


def _count_for(assignment, cohort):
    return sum(count for _, _, count in assignment["cohorts"][cohort]["legs"])


# --------------------------------------------------------------------------- #
# Booking action
# --------------------------------------------------------------------------- #
def book_backup_tanks(db, data):
    inputs.fields(data, ("booking_id", "shift_id", "booked_at", "travel_minutes"))
    booking_id = inputs.token(data["booking_id"], "booking_id")
    shift_id = inputs.token(data["shift_id"], "shift_id")
    booked_at = inputs.timestamp(data["booked_at"], "booked_at")
    travel = _parse_travel(data)
    shift = _shift(db, shift_id)
    if shift["status"] not in ("frozen", "active"):
        raise ServiceError(409, "shift_not_frozen", "Freeze the shift roster before booking backup tanks")
    existing = db.execute("SELECT * FROM backup_bookings WHERE booking_id=?", (booking_id,)).fetchone()
    digest = payload_hash({"travel": travel, "at": booked_at})
    if existing:
        if existing["shift_id"] != shift_id or existing["digest"] != digest:
            raise ServiceError(409, "booking_conflict", "Booking identifier already names different input")
        return _public_booking(db, existing)
    if db.execute("SELECT 1 FROM backup_bookings WHERE shift_id=?", (shift_id,)).fetchone():
        raise ServiceError(409, "booking_exists", "This shift already carries a backup booking")

    catalog = _catalog_for(db, shift["inventory_version"])
    frame = observations.load(db, shift["stream"], shift["revision"])
    scenarios = json.loads(shift["scenarios"])
    cohorts = json.loads(shift["cohorts"])
    ledger = json.loads(shift["ledger"])
    plans = plan_backup(catalog, frame.rows, scenarios, cohorts, ledger, travel, shift["arrival_deadline"])
    selected = _select_within_budget(plans, shift["rent_budget"], shift["time_budget"], shift["total_shifts"])

    db.execute("""
        INSERT INTO backup_bookings(booking_id, shift_id, stream, inventory_version, revision, booked_at,
            rent_budget, time_budget, total_shifts, travel_minutes, digest)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (booking_id, shift_id, shift["stream"], shift["inventory_version"], shift["revision"], booked_at,
          shift["rent_budget"], shift["time_budget"], shift["total_shifts"], encode(travel), digest))
    _store_plan(db, booking_id, 1, booked_at, "opening", None, selected, plans, shift["total_shifts"])
    return _public_booking(db, _booking(db, booking_id))


def _within_budget(plan, rent_budget, time_budget, total_shifts):
    # The moving team reports one average allowance in minutes. Each scenario's
    # fish-minutes are weighted by how many shift blocks that outage occupies, so the
    # weighted plan total is compared directly with the reported average allowance;
    # the response also exposes the per-shift average for visibility.
    return plan["rent"] <= rent_budget and plan["weighted_minutes"] <= time_budget


def _select_within_budget(plans, rent_budget, time_budget, total_shifts):
    affordable = [plan for plan in plans
                  if _within_budget(plan, rent_budget, time_budget, total_shifts)]
    if not affordable:
        raise ServiceError(409, "budget_exceeded",
                           "No Pareto plan fits both the rent and moving-time budgets")
    return affordable[0]

def _front_summary(front, total_shifts):
    return [{"rented_tanks": item["rented_tanks"], "rent": item["rent"],
             "weighted_minutes": item["weighted_minutes"],
             "average_minutes": _average(item["weighted_minutes"], total_shifts)}
            for item in front]


def _store_plan(db, booking_id, version, created_at, kind, ref, plan, front, total_shifts):
    db.execute("""
        INSERT INTO backup_plans(booking_id, version, created_at, kind, ref, rented_tanks, refunded_tanks,
            rent, weighted_minutes, arrangements, summary, digest)
        VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?)
    """, (booking_id, version, created_at, kind, ref, encode(plan["rented_tanks"]), plan["rent"],
          plan["weighted_minutes"], encode(plan["arrangements"]),
          encode(_front_summary(front, total_shifts)), payload_hash(plan)))


def _average(weighted, total_shifts):
    return round(weighted / total_shifts, 2) if total_shifts else 0


def _public_booking(db, booking):
    plan = _latest_plan(db, booking["booking_id"])
    total = booking["total_shifts"]
    return {
        "booking_id": booking["booking_id"], "shift_id": booking["shift_id"], "stream": booking["stream"],
        "inventory_version": booking["inventory_version"], "revision": booking["revision"],
        "booked_at": booking["booked_at"], "rent_budget": booking["rent_budget"],
        "time_budget": booking["time_budget"], "total_shifts": total,
        "status": "active",
        "plan_version": plan["version"], "plan_kind": plan["kind"],
        "rented_tanks": json.loads(plan["rented_tanks"]), "rent": plan["rent"],
        "weighted_minutes": plan["weighted_minutes"],
        "average_minutes": _average(plan["weighted_minutes"], total),
        "arrangements": json.loads(plan["arrangements"]),
        "pareto_front": _front_summary(json.loads(plan["summary"]), total),
        "digest": booking["digest"],
    }


def inspect_booking(db, data):
    inputs.fields(data, ("booking_id",))
    booking = _booking(db, inputs.token(data["booking_id"], "booking_id"))
    result = _public_booking(db, booking)
    history = [dict(row) for row in db.execute(
        "SELECT version, created_at, kind, ref, rented_tanks, refunded_tanks, rent, weighted_minutes "
        "FROM backup_plans WHERE booking_id=? ORDER BY version", (booking["booking_id"],))]
    result["history"] = [
        {"version": row["version"], "created_at": row["created_at"], "kind": row["kind"], "ref": row["ref"],
         "rented_tanks": json.loads(row["rented_tanks"]),
         "refunded_tanks": json.loads(row["refunded_tanks"]), "rent": row["rent"],
         "weighted_minutes": row["weighted_minutes"],
         "average_minutes": _average(row["weighted_minutes"], booking["total_shifts"])}
        for row in history]
    signoffs = [dict(row) for row in db.execute(
        "SELECT dispatch_no, circuits, signed_at, decision, plan_version FROM walk_in_signoffs "
        "WHERE booking_id=? ORDER BY signed_at, dispatch_no", (booking["booking_id"],))]
    result["signoffs"] = [row | {"circuits": json.loads(row["circuits"])} for row in signoffs]
    return result


# --------------------------------------------------------------------------- #
# Walk-in customers after opening
# --------------------------------------------------------------------------- #
def sign_walk_in(db, data):
    inputs.fields(data, ("dispatch_no", "shift_id", "circuits", "signed_at"))
    dispatch_no = inputs.token(data["dispatch_no"], "dispatch_no")
    shift_id = inputs.token(data["shift_id"], "shift_id")
    circuits = _tags(data["circuits"], "circuits", 8)
    signed_at = inputs.timestamp(data["signed_at"], "signed_at")
    shift = _shift(db, shift_id)
    if shift["status"] != "active":
        raise ServiceError(409, "shift_not_active", "Walk-in customers are handled only after work starts")

    previous = db.execute("SELECT * FROM walk_in_signoffs WHERE dispatch_no=?", (dispatch_no,)).fetchone()
    if previous:
        # Retrying the same dispatch number never occupies a route twice and returns the
        # the same recorded decision for the same shift.
        if previous["shift_id"] != shift_id:
            raise ServiceError(409, "dispatch_conflict", "Dispatch number already belongs to another shift")
        return _signoff_public(db, previous)

    booking_row = db.execute("SELECT * FROM backup_bookings WHERE shift_id=?", (shift_id,)).fetchone()
    if booking_row is None:
        raise ServiceError(409, "booking_missing", "Issue the backup booking before signing walk-ins")
    booking = _booking(db, booking_row["booking_id"])
    ledger = json.loads(shift["ledger"])
    occupied_circuits = set(ledger["circuits"])
    frame = observations.load(db, shift["stream"], shift["revision"])
    open_circuits = {row["circuit"] for row in frame.rows
                     if row["kind"] == "circuit" and row["closed"] is False}
    unknown = sorted(set(circuits) - open_circuits)
    if unknown:
        raise ServiceError(422, "circuit_unknown",
                           "Walk-in routes must be currently open spare routes: " + ",".join(unknown))
    already = set()
    for row in db.execute("SELECT circuits FROM walk_in_signoffs WHERE shift_id=? AND decision='approved'",
                          (shift_id,)):
        already.update(json.loads(row["circuits"]))
    clash = sorted(set(circuits) & (occupied_circuits | already))
    if clash:
        raise ServiceError(409, "circuit_taken", "Walk-in routes must be spare and not already taken: "
                           + ",".join(clash))

    plan = _latest_plan(db, booking["booking_id"])
    travel = json.loads(booking["travel_minutes"])
    catalog = _catalog_for(db, shift["inventory_version"])
    scenarios = json.loads(shift["scenarios"])
    cohorts = json.loads(shift["cohorts"])
    blocked = set(circuits) | already

    try:
        new_plan, front = _replan(db, booking, catalog, frame.rows, scenarios, cohorts, ledger, travel,
                                  blocked, json.loads(plan["rented_tanks"]))
    except ServiceError as exc:
        db.execute("""
            INSERT INTO walk_in_signoffs(dispatch_no, shift_id, booking_id, circuits, signed_at, decision,
                plan_version) VALUES (?, ?, ?, ?, ?, 'rejected', NULL)
        """, (dispatch_no, shift_id, booking["booking_id"], encode(circuits), signed_at))
        stored = db.execute("SELECT * FROM walk_in_signoffs WHERE dispatch_no=?", (dispatch_no,)).fetchone()
        return _signoff_public(db, stored) | {"reason": exc.code}

    version = plan["version"] + 1
    _store_replan(db, booking, version, signed_at, dispatch_no, new_plan, front)
    db.execute("""
        INSERT INTO walk_in_signoffs(dispatch_no, shift_id, booking_id, circuits, signed_at, decision,
            plan_version) VALUES (?, ?, ?, ?, ?, 'approved', ?)
    """, (dispatch_no, shift_id, booking["booking_id"], encode(circuits), signed_at, version))
    stored = db.execute("SELECT * FROM walk_in_signoffs WHERE dispatch_no=?", (dispatch_no,)).fetchone()
    return _signoff_public(db, stored)


def _replan(db, booking, catalog, frame_rows, scenarios, cohorts, ledger, travel_rows,
            blocked_circuits, originally_rented):
    """Re-rent only among tanks still reachable; dropped rentals are refunded."""
    adjusted_catalog = {tank_id: tank for tank_id, tank in catalog.items()
                        if tank["circuit"] not in blocked_circuits}
    shift = db.execute("SELECT arrival_deadline FROM maintenance_shifts WHERE shift_id=?",
                       (booking["shift_id"],)).fetchone()
    front = plan_backup(adjusted_catalog, frame_rows, scenarios, cohorts, ledger, travel_rows,
                        shift["arrival_deadline"])
    # Replan keeps the original two budget promises; each may be used for less than booked.
    affordable = [plan for plan in front
                  if _within_budget(plan, booking["rent_budget"], booking["time_budget"],
                                    booking["total_shifts"])]
    if not affordable:
        raise ServiceError(409, "replan_infeasible", "Remaining empty tanks cannot honor both budget numbers")
    chosen = affordable[0]
    chosen["refunded_tanks"] = sorted(set(originally_rented) - set(chosen["rented_tanks"]))
    return chosen, front


def _store_replan(db, booking, version, at, dispatch_no, plan, front):
    db.execute("""
        INSERT INTO backup_plans(booking_id, version, created_at, kind, ref, rented_tanks, refunded_tanks,
            rent, weighted_minutes, arrangements, summary, digest)
        VALUES (?, ?, ?, 'walk-in', ?, ?, ?, ?, ?, ?, ?, ?)
    """, (booking["booking_id"], version, at, dispatch_no, encode(plan["rented_tanks"]),
          encode(plan["refunded_tanks"]), plan["rent"], plan["weighted_minutes"],
          encode(plan["arrangements"]),
          encode(_front_summary(front, booking["total_shifts"])), payload_hash(plan)))


def _signoff_public(db, row):
    answer = dict(row) | {"circuits": json.loads(row["circuits"])}
    if row["plan_version"]:
        plan = db.execute("SELECT * FROM backup_plans WHERE booking_id=? AND version=?",
                          (row["booking_id"], row["plan_version"])).fetchone()
        answer["plan"] = {"version": plan["version"], "rented_tanks": json.loads(plan["rented_tanks"]),
                          "refunded_tanks": json.loads(plan["refunded_tanks"]),
                          "rent": plan["rent"], "weighted_minutes": plan["weighted_minutes"],
                          "average_minutes": _average(plan["weighted_minutes"],
                                                      _booking(db, row["booking_id"])["total_shifts"]),
                          "arrangements": json.loads(plan["arrangements"])}
    return answer


# --------------------------------------------------------------------------- #
# Late pump-stop outcomes
# --------------------------------------------------------------------------- #
def record_pump_outcome(db, data):
    inputs.fields(data, ("outcome_id", "shift_id", "scenario", "reported_at"))
    outcome_id = inputs.token(data["outcome_id"], "outcome_id")
    shift_id = inputs.token(data["shift_id"], "shift_id")
    scenario = inputs.token(data["scenario"], "scenario")
    reported_at = inputs.timestamp(data["reported_at"], "reported_at")
    shift = _shift(db, shift_id)
    if shift["status"] not in ("active", "closed"):
        raise ServiceError(409, "shift_not_active", "Pump outcomes arrive after work starts")
    previous = db.execute("SELECT * FROM pump_outcomes WHERE outcome_id=?", (outcome_id,)).fetchone()
    if previous:
        if (previous["scenario"], previous["shift_id"]) != (scenario, shift_id):
            raise ServiceError(409, "outcome_conflict", "Outcome identifier already names another event")
        return _outcome_public(db, previous)
    scenarios = json.loads(shift["scenarios"])
    if not any(item["scenario"] == scenario for item in scenarios):
        raise ServiceError(404, "scenario_unknown", "This outage pattern is not part of the shift roster")
    booking_row = db.execute("SELECT * FROM backup_bookings WHERE shift_id=?", (shift_id,)).fetchone()
    if booking_row is None:
        raise ServiceError(409, "booking_missing", "No booking exists for this shift")
    plan = _latest_plan(db, booking_row["booking_id"])
    arrangement = json.loads(plan["arrangements"])[scenario]
    db.execute("""
        INSERT INTO pump_outcomes(outcome_id, shift_id, booking_id, scenario, reported_at, plan_version,
            arrangement) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (outcome_id, shift_id, booking_row["booking_id"], scenario, reported_at, plan["version"],
          encode(arrangement)))
    return _outcome_public(db, db.execute("SELECT * FROM pump_outcomes WHERE outcome_id=?",
                                          (outcome_id,)).fetchone())


def _outcome_public(db, row):
    return {"outcome_id": row["outcome_id"], "shift_id": row["shift_id"], "booking_id": row["booking_id"],
            "scenario": row["scenario"], "reported_at": row["reported_at"], "plan_version": row["plan_version"],
            "arrangement": json.loads(row["arrangement"])}


ACTIONS = {
    "open-maintenance-shift": open_shift,
    "record-count-sheet": record_count_sheet,
    "resolve-count-dispute": resolve_count_dispute,
    "inspect-count-ledger": inspect_counts,
    "freeze-maintenance-shift": freeze_shift,
    "inspect-maintenance-shift": inspect_shift,
    "start-maintenance-shift": start_shift,
    "book-backup-tanks": book_backup_tanks,
    "inspect-backup-booking": inspect_booking,
    "sign-walk-in-dispatch": sign_walk_in,
    "record-pump-outcome": record_pump_outcome,
    "close-maintenance-shift": close_shift,
}
