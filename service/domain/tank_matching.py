"""Assign externally classified aquarium holding requests to independent tank circuits."""
from collections import defaultdict

from . import diagnostics as diag, inventory as fields


REQUIRED = ("placements", "deadline")
OPTIONAL = ("limit",)
TANK = ("id", "zone", "circuit", "approved_groups", "space", "ready_at", "bookable_until", "view_cost")


def asset(data):
    fields.fields(data, TANK)
    ready, end = fields.interval(data, "ready_at", "bookable_until")
    return {"id": fields.token(data["id"], "id"), "zone": fields.token(data["zone"], "zone"),
            "circuit": fields.token(data["circuit"], "circuit"), "approved_groups": fields.tags(data["approved_groups"], "approved_groups", 10),
            "space": fields.number(data["space"], "space", 1, 100), "ready_at": ready, "bookable_until": end,
            "view_cost": fields.number(data["view_cost"], "view_cost", 0, 20)}


def measurement(data):
    fields.fields(data, ("event", "kind"), ("circuit", "closed", "tank", "occupied", "cohort"))
    event = fields.token(data["event"], "event")
    kind = data["kind"]
    if kind == "circuit":
        fields.fields(data, ("event", "kind", "circuit", "closed"))
        return {"event": event, "kind": kind, "circuit": fields.token(data["circuit"], "circuit"),
                "closed": fields.boolean(data["closed"], "closed")}
    fields.fields(data, ("event", "kind", "tank", "occupied", "cohort"))
    if kind != "tank":
        raise ValueError("Measure circuit status or tank occupancy")
    amount = fields.number(data["occupied"], "occupied", 0, 500)
    cohort = fields.token(data["cohort"], "cohort")
    if (cohort == "empty") != (amount == 0):
        raise ValueError("An empty holding slot requires zero measured occupancy")
    return {"event": event, "kind": kind, "tank": fields.token(data["tank"], "tank"), "occupied": amount, "cohort": cohort}


def analyze(catalog, rows):
    controls = {row["circuit"]: row["closed"] for row in rows if row["kind"] == "circuit"}
    circuit_cohorts = defaultdict(set)
    seen, problems = set(), []
    for row in rows:
        event = row["event"]
        key = row["kind"], row.get("tank", row.get("circuit"))
        if key in seen:
            problems.append(diag.finding("duplicate_status", event, 1, {"asset": key[1]}))
            continue
        seen.add(key)
        if row["kind"] == "circuit":
            if not any(asset["circuit"] == row["circuit"] for asset in catalog.values()):
                problems.append(diag.finding("unknown_circuit", event, 1, {"circuit": row["circuit"]}))
            continue
        tank = catalog.get(row["tank"])
        if not tank:
            problems.append(diag.finding("unknown_tank", event, 1, {"tank": row["tank"]}))
            continue
        circuit = tank["circuit"]
        occupied = row["occupied"]
        if occupied > tank["space"]:
            problems.append(diag.finding("occupancy_capacity", event, occupied - tank["space"], {"space": tank["space"], "occupied": occupied}))
        if occupied:
            circuit_cohorts[circuit].add(row["cohort"])
            if controls.get(circuit) is True:
                problems.append(diag.finding("closed_circuit_occupied", event, occupied, {"circuit": circuit, "tank": tank["id"]}))
    for circuit, cohorts in sorted(circuit_cohorts.items()):
        if len(cohorts) > 1:
            problems.append(diag.finding("circuit_separation", circuit, len(cohorts) - 1, {"cohorts": sorted(cohorts)}))
    return problems


def query(data):
    raw = data["placements"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
        raise ValueError("Plan 1–4 externally approved holding requests")
    placements = {}
    deadline = fields.timestamp(data["deadline"], "deadline")
    for row in raw:
        fields.fields(row, ("cohort", "group", "space", "available_zone", "end_at"))
        cohort = fields.token(row["cohort"], "cohort")
        if cohort in placements or cohort == "empty":
            raise ValueError("Cohort identifiers must be distinct and nonempty")
        placements[cohort] = {"group": fields.token(row["group"], "group").lower(),
                              "space": fields.number(row["space"], "space", 1, 100),
                              "available_zone": fields.token(row["available_zone"], "available_zone"),
                              "end_at": fields.timestamp(row["end_at"], "end_at")}
    return {"placements": placements, "deadline": deadline, "limit": fields.number(data.get("limit", 3), "limit", 1, 8)}


def locate(catalog, rows, request, at):
    status = {row["tank"]: row for row in rows if row["kind"] == "tank"}
    explicit = {row["circuit"] for row in rows if row["kind"] == "circuit" and not row["closed"]}
    occupied_circuits = {catalog[row["tank"]]["circuit"] for row in status.values() if row["occupied"] and row["tank"] in catalog}
    answer = {}
    for name, plan in request["placements"].items():
        answer[name] = []
        for tank in catalog.values():
            circuit = tank["circuit"]
            begin = max(at, tank["ready_at"])
            if circuit not in explicit or circuit in occupied_circuits or tank["id"] not in status:
                continue
            if not begin <= request["deadline"] or not begin < plan["end_at"] <= tank["bookable_until"]:
                continue
            if plan["available_zone"] != tank["zone"] or plan["group"] not in tank["approved_groups"] or tank["space"] < plan["space"]:
                continue
            cost = (tank["space"] - plan["space"]) * 5 + (begin - at) // 60 + tank["view_cost"]
            answer[name].append((cost, tank["id"], circuit, begin))
        answer[name].sort()
    return answer


def rank(catalog, rows, request, at):
    usable = locate(catalog, rows, request, at)
    order = sorted(usable, key=lambda name: (len(usable[name]), name))
    best, selected = [], {}

    def match(offset, circuits, cost):
        if len(best) == request["limit"] and cost > -best[-1]["score"]:
            return
        if offset == len(order):
            evidence = {key: {"tank": tank, "circuit": circuit, "ready": start} for key, (tank, circuit, start) in sorted(selected.items())}
            identity = "+".join(row["tank"] for row in evidence.values())
            best.append({"id": identity, "score": -cost, "placements": evidence, "release_until": request["deadline"]})
            best.sort(key=lambda item: (-item["score"], item["id"]))
            del best[request["limit"]:]
            return
        key = order[offset]
        for charge, tank, circuit, start in usable[key]:
            if circuit in circuits:
                continue
            selected[key] = tank, circuit, start
            match(offset + 1, circuits | {circuit}, cost + charge)
            del selected[key]
    match(0, set(), 0)
    return best


def circuit_overview(db, data):
    from . import observations
    fields.fields(data, ("stream",))
    snapshot = observations.current_version(db, fields.token(data["stream"], "stream"))
    catalog = observations.known_inventory(db, snapshot)
    availability = defaultdict(lambda: {"reported_closed": None, "seats": 0, "measured_occupied": 0})
    for row in catalog.values():
        availability[row["circuit"]]["seats"] += row["space"]
    for row in snapshot.rows:
        if row["kind"] == "circuit" and row["circuit"] in availability:
            availability[row["circuit"]]["reported_closed"] = row["closed"]
        if row["kind"] == "tank" and row["tank"] in catalog:
            availability[catalog[row["tank"]]["circuit"]]["measured_occupied"] += row["occupied"]
    return snapshot.describe() | {"circuits": dict(availability)}


ACTIONS = {"inspect-aquarium-circuits": circuit_overview}
