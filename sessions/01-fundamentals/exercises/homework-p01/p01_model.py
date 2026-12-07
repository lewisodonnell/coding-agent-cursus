"""P01 model: EV linehaul scheduling and charging, as a MILP solved with HiGHS (highspy).

Each truck's day is a path of links: it leaves home at 00:00, drives a chain of legs it can
reach in time, and returns home by 24:00. The link into a leg fixes where and how long the
truck waits before it, and a truck may charge only in a half-hour slot that lies inside one of
its waits. `python p01_model.py` writes solution.json in the format of README.md; prove it
with `uv run python p01_checker.py` and `uv run pytest exercises/homework-p01/p01_contract.py`
(from sessions/01-fundamentals).
"""

import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path

import highspy
from highspy.highs import highs_var as Var

DATA_DIR = Path(__file__).parent / "data"

SLOT = 30  # minutes in a charging slot
DAY = 24 * 60  # minutes in the day: 24:00 is minute 1440
CHARGERS = ("slow", "fast")


@dataclass(frozen=True)
class Trip:
    origin: str
    destination: str
    start: int
    end: int
    energy: float
    penalty: float


@dataclass(frozen=True)
class Vehicle:
    home: str
    min_soc: float
    initial_soc: float
    max_soc: float
    max_charge_kw: float
    maintenance: tuple[int, int] | None


@dataclass(frozen=True)
class Depot:
    chargers: dict[str, int]
    kw: dict[str, float]


@dataclass(frozen=True)
class Instance:
    trips: dict[str, Trip]
    vehicles: dict[str, Vehicle]
    depots: dict[str, Depot]
    deadhead: dict[tuple[str, str], tuple[int, float]]  # (from, to) -> (minutes, kWh)
    tariffs: list[tuple[int, int, float]]  # (start, end, price per kWh)
    deadhead_cost_per_minute: float
    degradation_cost_per_kwh: float


@dataclass(frozen=True)
class Link:
    """One step of a truck's day, from leg `source` to leg `target`.

    `None` as source is the truck leaving home at 00:00; `None` as target is the truck back home
    by 24:00. The deadhead drive is [arrival - minutes, arrival); the truck then waits at
    wait_depot over [arrival, wait_end), where wait_end is the target leg's start (or 24:00).
    """

    source: str | None
    target: str | None
    minutes: int
    kwh: float
    arrival: int
    wait_end: int
    wait_depot: str


def parse_time(text: str) -> int:
    """Minutes after midnight for 'HH:MM', from 00:00 to 24:00; ValueError for anything else."""
    digits = text[:2] + text[3:]
    if len(text) != 5 or text[2] != ":" or not (digits.isascii() and digits.isdigit()):
        raise ValueError(f"bad time {text!r}")
    minutes = int(text[3:])
    value = int(text[:2]) * 60 + minutes
    if minutes > 59 or value > DAY:
        raise ValueError(f"bad time {text!r}")
    return value


def hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _rows(data_dir: Path, name: str) -> list[dict[str, str]]:
    with (data_dir / name).open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def load_instance(data_dir: Path | str = DATA_DIR) -> Instance:
    """Read the six CSVs of the instance in data_dir."""
    data_dir = Path(data_dir)
    parameters = {row["parameter"]: float(row["value"]) for row in _rows(data_dir, "parameters.csv")}
    return Instance(
        trips={
            row["trip_id"]: Trip(
                origin=row["origin_depot"],
                destination=row["destination_depot"],
                start=parse_time(row["start_time"]),
                end=parse_time(row["end_time"]),
                energy=float(row["energy_kwh"]),
                penalty=float(row["cancel_penalty"]),
            )
            for row in _rows(data_dir, "trips.csv")
        },
        vehicles={
            row["vehicle_id"]: Vehicle(
                home=row["home_depot"],
                min_soc=float(row["min_soc_kwh"]),
                initial_soc=float(row["initial_soc_kwh"]),
                max_soc=float(row["max_soc_kwh"]),
                max_charge_kw=float(row["max_charge_kw"]),
                maintenance=(
                    (parse_time(row["maintenance_start"]), parse_time(row["maintenance_end"]))
                    if row["maintenance_start"]
                    else None
                ),
            )
            for row in _rows(data_dir, "vehicles.csv")
        },
        depots={
            row["depot"]: Depot(
                chargers={kind: int(row[f"chargers_{kind}"]) for kind in CHARGERS},
                kw={kind: float(row[f"{kind}_kw"]) for kind in CHARGERS},
            )
            for row in _rows(data_dir, "depots.csv")
        },
        deadhead={
            (row["from_depot"], row["to_depot"]): (int(row["minutes"]), float(row["energy_kwh"]))
            for row in _rows(data_dir, "deadhead_minutes.csv")
        },
        tariffs=[
            (parse_time(row["start_time"]), parse_time(row["end_time"]), float(row["price_per_kwh"]))
            for row in _rows(data_dir, "tariff_blocks.csv")
        ],
        deadhead_cost_per_minute=parameters["deadhead_cost_per_minute"],
        degradation_cost_per_kwh=parameters["degradation_cost_per_kwh"],
    )


def price_at(instance: Instance, minute: int) -> float:
    """Price per kWh of the tariff block that contains `minute`."""
    for start, end, price in instance.tariffs:
        if start <= minute < end:
            return price
    raise ValueError(f"no tariff block contains minute {minute}")


def overlaps(start: int, end: int, window: tuple[int, int] | None) -> bool:
    """True when the non-empty interval [start, end) shares a minute with the window."""
    return window is not None and start < end and start < window[1] and window[0] < end


def covered_slots(start: int, end: int) -> range:
    """The half-hour slots that lie whole inside [start, end)."""
    return range(-(-start // SLOT), end // SLOT)


def end_slot(minute: int) -> int:
    """The slot holding the last minute of a drive that ends at `minute` (0 < minute <= 24:00)."""
    if not 0 < minute <= DAY:
        raise ValueError(f"a drive cannot end at minute {minute}")
    return -(-minute // SLOT) - 1


def build_links(instance: Instance, vid: str) -> list[Link]:
    """Every link truck `vid` can make in time without touching its maintenance window."""
    vehicle = instance.vehicles[vid]
    window = vehicle.maintenance
    legs = {tid: trip for tid, trip in instance.trips.items() if not overlaps(trip.start, trip.end, window)}
    # Where the truck can be and when it leaves (home at 00:00, or the end of a leg) ...
    sources: list[tuple[str | None, str, int]] = [(None, vehicle.home, 0)]
    sources += [(tid, trip.destination, trip.end) for tid, trip in legs.items()]
    # ... and where it must be next, by when (the start of a leg, or home by 24:00).
    targets: list[tuple[str | None, str, int]] = [(tid, trip.origin, trip.start) for tid, trip in legs.items()]
    targets.append((None, vehicle.home, DAY))
    links: list[Link] = []
    for source, here, departs in sources:
        for target, there, deadline in targets:
            minutes, kwh = instance.deadhead[here, there]
            arrival = departs + minutes
            if arrival <= deadline and not overlaps(departs, arrival, window):
                links.append(Link(source, target, minutes, kwh, arrival, deadline, there))
    return links


def charging_options(instance: Instance, vid: str, links: list[Link]) -> set[tuple[int, str, str]]:
    """(slot, depot, charger type) where truck `vid` could charge.

    The slot lies whole inside one of its waits, the depot has that type of charger, and the
    slot is clear of the truck's maintenance window.
    """
    window = instance.vehicles[vid].maintenance
    options: set[tuple[int, str, str]] = set()
    for link in links:
        kinds = [kind for kind in CHARGERS if instance.depots[link.wait_depot].chargers[kind] >= 1]
        for slot in covered_slots(link.arrival, link.wait_end):
            if not overlaps(slot * SLOT, (slot + 1) * SLOT, window):
                options.update((slot, link.wait_depot, kind) for kind in kinds)
    return options


def charge_limit(instance: Instance, vid: str, depot: str, kind: str) -> float:
    """Most kWh truck `vid` can take in one slot: the slower of truck and charger, for 30 minutes."""
    return min(instance.depots[depot].kw[kind], instance.vehicles[vid].max_charge_kw) * SLOT / 60


@dataclass
class ModelVars:
    """The model's variables, keyed so that a plan can be read back from the solver."""

    links: dict[str, list[Link]]  # truck -> the links it can use
    x: dict[tuple[str, int], Var]  # (truck, index in links[truck]): the truck uses that link
    assign: dict[tuple[str, str], Var]  # (truck, leg): the truck drives the leg
    cancel: dict[str, Var]  # leg: the leg is cancelled
    y: dict[tuple[str, int, str, str], Var]  # (truck, slot, depot, charger type): it charges there
    e: dict[tuple[str, int, str, str], Var]  # same key: the kWh it receives in that slot
    soc: dict[tuple[str, int], Var]  # (truck, half-hour mark 0..48): its battery level, kWh


def build_model(instance: Instance) -> tuple[highspy.Highs, ModelVars]:
    """The MILP of the instance, following the rules of PROBLEM.md, and its variables."""
    h = highspy.Highs()
    h.silent()
    mv = ModelVars(
        links={vid: build_links(instance, vid) for vid in instance.vehicles},
        x={},
        assign={},
        cancel={tid: h.addBinary(obj=trip.penalty, name=f"cancel_{tid}") for tid, trip in instance.trips.items()},
        y={},
        e={},
        soc={},
    )
    for vid in instance.vehicles:
        _add_route(h, instance, mv, vid)
        _add_energy(h, instance, mv, vid)
    # Coverage: one truck drives each leg, or the leg is cancelled.
    for tid in instance.trips:
        drivers = [mv.assign[vid, tid] for vid in instance.vehicles if (vid, tid) in mv.assign]
        h.addConstr(h.qsum(drivers) + mv.cancel[tid] == 1)
    # Charger capacity: no more trucks on a depot's chargers of one type than it has, in any slot.
    on_charger: dict[tuple[int, str, str], list[Var]] = {}
    for (_, slot, depot, kind), plugged in mv.y.items():
        on_charger.setdefault((slot, depot, kind), []).append(plugged)
    for (slot, depot, kind), trucks in on_charger.items():
        h.addConstr(h.qsum(trucks) <= instance.depots[depot].chargers[kind])
    return h, mv


def _add_route(h: highspy.Highs, instance: Instance, mv: ModelVars, vid: str) -> None:
    """Sequence for truck `vid`: one path of links from home at 00:00 back home by 24:00."""
    into: dict[str | None, list[Var]] = {}
    out_of: dict[str | None, list[Var]] = {}
    for index, link in enumerate(mv.links[vid]):
        var = h.addBinary(obj=instance.deadhead_cost_per_minute * link.minutes, name=f"x_{vid}_{index}")
        mv.x[vid, index] = var
        out_of.setdefault(link.source, []).append(var)
        into.setdefault(link.target, []).append(var)
    # The path leaves home once ...
    h.addConstr(h.qsum(out_of[None]) == 1)
    # ... and the truck drives a leg when the path enters it; the path then leaves it once.
    for tid in instance.trips:
        if tid in into or tid in out_of:
            mv.assign[vid, tid] = h.addBinary(name=f"assign_{vid}_{tid}")
            h.addConstr(h.qsum(into.get(tid, [])) == mv.assign[vid, tid])
            h.addConstr(h.qsum(out_of.get(tid, [])) == mv.assign[vid, tid])


def _add_energy(h: highspy.Highs, instance: Instance, mv: ModelVars, vid: str) -> None:
    """Charging and state of charge for truck `vid`, on top of its route."""
    vehicle = instance.vehicles[vid]
    links = mv.links[vid]
    # The links whose wait keeps the truck at a depot through a whole slot.
    waiting: dict[tuple[int, str], list[Var]] = {}
    for index, link in enumerate(links):
        for slot in covered_slots(link.arrival, link.wait_end):
            waiting.setdefault((slot, link.wait_depot), []).append(mv.x[vid, index])
    # The battery's energy flow in each slot: + the kWh charged, - each drive that ends in it.
    flow: dict[int, list[tuple[float, Var]]] = {}
    plugged: dict[tuple[int, str], list[Var]] = {}
    for slot, depot, kind in sorted(charging_options(instance, vid, links)):
        key = (vid, slot, depot, kind)
        limit = charge_limit(instance, vid, depot, kind)
        price = price_at(instance, slot * SLOT) + instance.degradation_cost_per_kwh
        mv.y[key] = h.addBinary(name=f"y_{vid}_{slot}_{depot}_{kind}")
        mv.e[key] = h.addVariable(lb=0.0, ub=limit, obj=price, name=f"e_{vid}_{slot}_{depot}_{kind}")
        # Power: kWh only on a charger, and at most the slower of truck and charger for 30 minutes.
        h.addConstr(mv.e[key] - limit * mv.y[key] <= 0)
        plugged.setdefault((slot, depot), []).append(mv.y[key])
        flow.setdefault(slot, []).append((1.0, mv.e[key]))
    # Window: at most one charger in a slot, at the depot where the truck waits through it.
    for (slot, depot), chargers in plugged.items():
        h.addConstr(h.qsum(chargers) - h.qsum(waiting[slot, depot]) <= 0)
    for tid, trip in instance.trips.items():
        if (vid, tid) in mv.assign and trip.energy:
            flow.setdefault(end_slot(trip.end), []).append((-trip.energy, mv.assign[vid, tid]))
    for index, link in enumerate(links):
        if link.kwh:
            flow.setdefault(end_slot(link.arrival), []).append((-link.kwh, mv.x[vid, index]))
    # State of charge at each half-hour mark: within the battery's limits, starting at the
    # initial level and ending the day at least there.
    marks = DAY // SLOT
    for mark in range(marks + 1):
        low, high = vehicle.min_soc, vehicle.max_soc
        if mark == 0:
            low = high = vehicle.initial_soc
        elif mark == marks:
            low = max(low, vehicle.initial_soc)
        mv.soc[vid, mark] = h.addVariable(lb=low, ub=high, name=f"soc_{vid}_{mark}")
    for slot in range(marks):
        change = h.qsum([coefficient * var for coefficient, var in flow.get(slot, [])])
        h.addConstr(mv.soc[vid, slot + 1] - mv.soc[vid, slot] - change == 0)


# HiGHS stops that can leave a plan in hand (the incumbent) without proving it optimal.
STOPPED_EARLY = (
    highspy.HighsModelStatus.kTimeLimit,
    highspy.HighsModelStatus.kIterationLimit,
    highspy.HighsModelStatus.kSolutionLimit,
    highspy.HighsModelStatus.kInterrupt,
    highspy.HighsModelStatus.kHighsInterrupt,  # ty: ignore[unresolved-attribute]  # highspy's stub lacks it
    highspy.HighsModelStatus.kObjectiveBound,
    highspy.HighsModelStatus.kObjectiveTarget,
    highspy.HighsModelStatus.kMemoryLimit,
)


def contract_status(model_status: highspy.HighsModelStatus, has_solution: bool) -> str:
    """Translate a HiGHS model status into 'optimal', 'feasible' or 'no_solution'.

    A proven optimum is 'optimal'. A stop on the time limit with an incumbent is
    'feasible', never 'optimal'. No primal solution is 'no_solution', whatever the status.
    """
    if not has_solution:
        return "no_solution"
    if model_status == highspy.HighsModelStatus.kOptimal:
        return "optimal"
    if model_status in STOPPED_EARLY:
        return "feasible"
    return "no_solution"


def solve(data_dir=DATA_DIR, time_limit=120.0):
    """Solve the instance in data_dir and return a JSON-serialisable solution dict.

    The dict has status, objective, assign, cancel and charge (see README.md), and
    optionally solve_seconds.
    """
    instance = load_instance(data_dir)
    h, mv = build_model(instance)
    h.setOptionValue("time_limit", float(time_limit))
    h.setOptionValue("mip_rel_gap", 0.0)  # the default, 1e-4, may stop ~0.08 above the optimum
    h.setOptionValue("mip_feasibility_tolerance", 1e-9)  # well inside the checker's 1e-6
    started = time.perf_counter()
    h.minimize()
    seconds = round(time.perf_counter() - started, 3)
    info = h.getInfo()
    has_solution = int(info.primal_solution_status) == int(highspy.SolutionStatus.kSolutionStatusFeasible)
    status = contract_status(h.getModelStatus(), has_solution)
    if status == "no_solution":
        return {"status": status, "objective": None, "assign": {}, "cancel": {}, "charge": {}, "solve_seconds": seconds}
    assign: dict[str, dict[str, float]] = {}
    for (vid, tid), value in zip(mv.assign, h.vals(list(mv.assign.values()))):
        assign.setdefault(vid, {})[tid] = float(value)
    cancel = {tid: float(value) for tid, value in zip(mv.cancel, h.vals(list(mv.cancel.values())))}
    # One entry per real charge: the checker counts every entry, even at 0 kWh, against charger
    # capacity. The keys of mv.y come in slot order for each truck, so the entries do too.
    charge: dict[str, list[dict[str, str | float]]] = {}
    keys = list(mv.y)
    plugged = h.vals([mv.y[key] for key in keys])
    received = h.vals([mv.e[key] for key in keys])
    for (vid, slot, depot, kind), on, kwh in zip(keys, plugged, received):
        if on > 0.5 and kwh > 1e-7:
            kwh = min(float(kwh), charge_limit(instance, vid, depot, kind))
            charge.setdefault(vid, []).append({"slot": hhmm(slot * SLOT), "charger": kind, "kwh": kwh})
    return {
        "status": status,
        "objective": float(info.objective_function_value),
        "assign": assign,
        "cancel": cancel,
        "charge": charge,
        "solve_seconds": seconds,
    }


if __name__ == "__main__":
    solution = solve()
    Path(__file__).with_name("solution.json").write_text(json.dumps(solution, indent=1), encoding="utf-8")
    print(f"status {solution['status']}, objective {solution['objective']}; wrote solution.json")
