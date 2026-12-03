"""Part 4: review web app (backend).

Loads a plan, replays the reviewer's edits on top of it, re-checks every rule
with the rules engine in task2.py, and serves the review page.

    pip install fastapi uvicorn
    python task1-3/server.py               # then open http://127.0.0.1:8000
    python task1-3/server.py --data data   # folder with the <plan>_floor.json files

What is computed and what a person decides are kept apart:
  - <plan>_floor.json      computed by the reader (task1). Never edited here.
  - <plan>_floor_aps.json  computed by the placer (task2). Never edited here.
  - <plan>_events.jsonl    the reviewer's edits, one per line, append-only:
                           move_ap, add_ap, delete_ap, name_room, confirm and approve.
The current layout = the computed APs + every event replayed in order. Re-running
the reader or the placer replaces the computed files but never the events.
"""
import argparse
import copy
import json
import os
import sys
from datetime import datetime, timezone
import uvicorn
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from shapely.geometry import Polygon
from shapely.ops import unary_union

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))              # task2.py in the repo root, or
sys.path.insert(0, os.path.join(HERE, "..", "task1-3"))   # in task1-3/ (checked first)
import task2  # noqa: E402

DATA_DIR = os.path.join(HERE, "..", "data")
DATASET_DIR = os.path.join(HERE, "..", "dataset")   # where task3.py saved <plan>_parts.json

# Names a reviewer can pick for a room the reader could not name (no typing).
ROOM_NAMES = ["Office", "Meeting room", "Open plan", "Kitchen", "Store", "Toilet", "Corridor", "Reception"]
ACTIONS = ("move_ap", "add_ap", "delete_ap", "approve", "name_room", "confirm")
app = FastAPI(title="AP review")
_cache = {}  # plan name -> floor, grid and computed APs (loaded once)


# ---------------------------------------------------------------- loading

def floor_path(plan):
    return os.path.join(DATA_DIR, f"{plan}_floor.json")


def events_path(plan):
    return os.path.join(DATA_DIR, f"{plan}_events.jsonl")


def load_plan(plan):
    """Floor, coverage grid and starting APs for a plan. Built once, then kept in memory."""
    if plan in _cache:
        return _cache[plan]
    if not os.path.exists(floor_path(plan)):
        raise HTTPException(404, f"no {plan}_floor.json in {DATA_DIR}")
    floor = json.load(open(floor_path(plan)))
    aps_file = os.path.join(DATA_DIR, f"{plan}_floor_aps.json")
    if floor.get("aps_reference"):                    # plan A: the engineer's layout
        aps, source = floor["aps_reference"], "engineer"
    elif os.path.exists(aps_file):                    # other plans: the placer's layout
        aps, source = json.load(open(aps_file))["aps"], "placer"
    else:
        aps, source = [], "none (run task2.py first)"
    base = [{"id": a["id"], "position": list(a["position"]), "type": a.get("type", "ceiling"),
             **({"room": a["room"]} if "room" in a else {})} for a in aps]
    _cache[plan] = {"floor": floor, "grid": task2.build_grid(floor), "base_aps": base, "source": source}
    return _cache[plan]


def read_events(plan):
    if not os.path.exists(events_path(plan)):
        return []
    with open(events_path(plan)) as f:
        return [json.loads(line) for line in f if line.strip()]


def replay(base_aps, events):
    """Apply the reviewer's events, in order, to the computed APs."""
    aps = {a["id"]: copy.deepcopy(a) for a in base_aps}
    for e in events:
        if e["action"] == "move_ap" and e["target"] in aps:
            aps[e["target"]]["position"] = list(e["after"]["position"])
        elif e["action"] == "add_ap":
            aps[e["target"]] = {"id": e["target"], "position": list(e["after"]["position"]),
                                "type": e["after"].get("type", "ceiling")}
        elif e["action"] == "delete_ap":
            aps.pop(e["target"], None)
        # "approve" events do not change the layout
    return list(aps.values())


def fingerprint(aps):
    """Identifies a layout, so an approval can tell whether the layout changed after it."""
    return json.dumps(sorted((a["id"], round(a["position"][0]), round(a["position"][1]), a.get("type", "ceiling"))
                             for a in aps))


def approval_status(events, aps):
    """The latest approval, and whether the layout has changed since."""
    last = next((e for e in reversed(events) if e["action"] == "approve"), None)
    if not last:
        return None
    return {"who": last["who"], "time": last["time"], "open_problems": last.get("open_problems", 0),
            "stale": last.get("layout") != fingerprint(aps)}


# ---------------------------------------------------------------- to-do list

def room_names(floor, events):
    """Room names after the reviewer's name_room events. floor.json itself is never changed."""
    names = {r["id"]: r["name"] for r in floor["rooms"]}
    for e in events:
        if e["action"] == "name_room":
            names[e["target"]] = e["after"]["name"]
    return names


def load_parts(plan):
    path = os.path.join(DATASET_DIR, f"{plan}_parts.json")
    return json.load(open(path)) if os.path.exists(path) else []


def build_todo(floor, names, problems, parts, events):
    """What a reviewer still has to look at. Generated from the data on every request.

    Each item says how it is cleared:
      pick     choose a room name from a list      -> name_room event
      confirm  click "Looks right"                 -> confirm event
      fix      edit APs until the rules engine no longer reports it (clears by itself)
    """
    confirmed = {e["target"] for e in events if e["action"] == "confirm"}
    by_id = {r["id"]: r for r in floor["rooms"]}
    todo = []

    for r in floor["rooms"]:                                   # 1. rooms with no name
        if not names.get(r["id"]):
            todo.append({"id": f"room:{r['id']}", "kind": "pick", "target": r["id"],
                         "text": f"{r['id']} has no name. What is this room?", "at": centre(r["points"])})

    overlaps = {o["door"]: o["columns"] for o in floor.get("overlapping_columns", [])}
    for d in floor["doors"]:                                   # 2. doors the reader was unsure about
        if d.get("confidence", 1) < 1 and f"door:{d['id']}" not in confirmed:
            why = (f"a column ({', '.join(overlaps[d['id']])}) is in its opening" if d["id"] in overlaps
                   else f"it joins {' and '.join(d['joins']) or 'nothing'}")
            todo.append({"id": f"door:{d['id']}", "kind": "confirm", "target": f"door:{d['id']}",
                         "text": f"{d['id']}: {why}.", "at": d["center"]})

    cut = {}                                                   # 3. rooms cut into several pieces
    for part in parts:
        for rid in part["rooms"]:
            cut.setdefault(rid, []).append(part["id"])
    for rid, ids in sorted(cut.items()):
        if len(ids) > 1 and f"piece:{rid}" not in confirmed:
            room = by_id.get(rid)
            todo.append({"id": f"piece:{rid}", "kind": "confirm", "target": f"piece:{rid}",
                         "text": f"{names.get(rid) or rid} is cut into {len(ids)} pieces. Check the cuts look sensible.",
                         "at": centre(room["points"]) if room else None, "show_parts": True,
                         "box": bounds(room["points"]) if room else None})

    for i, pr in enumerate(problems):                          # 4. rule problems
        todo.append({"id": f"rule:{i}", "kind": "fix", "target": None,
                     "text": f"{pr['rule']}: {pr['detail']}", "at": pr.get("at"), "ap_ids": pr["ap_ids"]})
    return todo


def bounds(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def centre(points):
    return [round(sum(p[0] for p in points) / len(points)), round(sum(p[1] for p in points) / len(points))]


# ---------------------------------------------------------------- state sent to the page

def label_points(floor):
    """Where to write each room's name: inside the room but off any core or comms room
    that overlaps it. Computed for display only, never stored."""
    inside = unary_union([Polygon(o["points"]) for o in floor["obstacles"] + floor["comms_rooms"]] or [Polygon()])
    out = {}
    for r in floor["rooms"]:
        free = Polygon(r["points"]).difference(inside)
        if free.geom_type == "MultiPolygon":
            free = max(free.geoms, key=lambda g: g.area)
        if free.is_empty:
            free = Polygon(r["points"])
        out[r["id"]] = [round(c) for c in free.representative_point().coords[0]]
    return out

def current_state(plan):
    p = load_plan(plan)
    floor, grid = p["floor"], p["grid"]
    events = read_events(plan)
    layout = replay(p["base_aps"], events)
    aps = task2.plan_cables(floor, layout)
    problems = task2.check_all(floor, aps, grid=grid)

    names = room_names(floor, events)
    parts = load_parts(plan)

    # Dots that need coverage but are more than 12 m (through the building) from every AP.
    dist = task2.compute_signal_distances(grid, aps)
    gap = grid["needs"] & ~(dist <= task2.coverage_range)

    return {
        "plan": plan,
        "source": p["source"],
        "floor": {**{k: floor.get(k, []) for k in ("walls", "doors", "columns", "obstacles", "comms_rooms")},
                  "rooms": [dict(r, name=names[r["id"]]) for r in floor["rooms"]]},
        "parts": parts,
        "todo": build_todo(floor, names, problems, parts, events),
        "room_names": ROOM_NAMES,
        "labels": label_points(floor),
        "grid_size": task2.grid_size,
        "aps": [{"id": a["id"], "position": a["position"], "type": a.get("type", "ceiling"),
                 "comms_room": a.get("comms_room"), "cable": a.get("cable")} for a in aps],
        "problems": problems,
        "uncovered": np.round(np.stack([grid["x"][gap], grid["y"][gap]], 1)).astype(int).tolist(),
        "events": sum(e["action"] != "approve" for e in events),   # edits only
        "approval": approval_status(events, layout),
    }


# ---------------------------------------------------------------- API


class Event(BaseModel):
    who: str
    action: str                   # move_ap, add_ap, delete_ap, approve, name_room or confirm
    target: str = ""              # AP id (add_ap: ignored, the server picks the id)
    after: dict = {}              # move_ap: {"position": [x, y]}; add_ap: {"position": [x, y], "type": ...}


def clean_position(after):
    pos = after.get("position")
    if not (isinstance(pos, list) and len(pos) == 2):
        raise HTTPException(400, "after.position must be [x, y]")
    try:
        return [round(float(pos[0])), round(float(pos[1]))]
    except (TypeError, ValueError):
        raise HTTPException(400, "after.position must be two numbers")


@app.get("/")
def page():
    return FileResponse(os.path.join(HERE, "static", "index.html"))


@app.get("/api/plans")
def plans():
    return sorted(f[:-len("_floor.json")] for f in os.listdir(DATA_DIR) if f.endswith("_floor.json"))


@app.get("/api/plans/{plan}")
def get_plan(plan: str):
    return current_state(plan)


@app.post("/api/plans/{plan}/events")
def add_event(plan: str, event: Event):
    """Record one edit (never overwrite), then return the re-checked layout."""
    if event.action not in ACTIONS:
        raise HTTPException(400, f"unknown action {event.action}")
    if not event.who.strip():
        raise HTTPException(400, "say who made the edit")
    p = load_plan(plan)
    events = read_events(plan)
    layout = replay(p["base_aps"], events)
    aps = {a["id"]: a for a in layout}
    record = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "who": event.who.strip(),
        "action": event.action,
    }

    if event.action == "name_room":
        rooms = {r["id"] for r in p["floor"]["rooms"]}
        if event.target not in rooms:
            raise HTTPException(404, f"no room {event.target}")
        name = event.after.get("name")
        if name not in ROOM_NAMES:
            raise HTTPException(400, f"name must be one of: {', '.join(ROOM_NAMES)}")
        record["target"] = event.target
        record["before"] = {"name": room_names(p["floor"], events)[event.target]}
        record["after"] = {"name": name}
    elif event.action == "confirm":
        todo_ids = {t["target"] for t in current_state(plan)["todo"] if t["kind"] == "confirm"}
        if event.target not in todo_ids:
            raise HTTPException(404, f"nothing to confirm called {event.target}")
        record["target"] = event.target
        record["after"] = {"confirmed": True}
    elif event.action == "approve":
        state = current_state(plan)
        record["open_problems"] = len(state["problems"])
        record["layout"] = fingerprint(layout)
        # The frozen snapshot the exporter (task3.py) uses. Later edits do not change it
        # until the next approval.
        with open(os.path.join(DATA_DIR, f"{plan}_floor_reviewed.json"), "w") as f:
            json.dump({"plan": plan, "approved_by": record["who"], "approved_at": record["time"],
                       "events_applied": len(events), "problems_at_approval": state["problems"],
                       "aps": state["aps"]}, f, indent=1)
    elif event.action == "add_ap":
        kind = event.after.get("type", "ceiling")
        if kind not in ("ceiling", "wall"):
            raise HTTPException(400, "type must be ceiling or wall")
        used = {a["id"] for a in p["base_aps"]} | {e["target"] for e in events if e["action"] == "add_ap"}
        n = 1 + max([int(i[3:]) for i in used if i.startswith("ap_") and i[3:].isdigit()] or [0])
        record["target"] = f"ap_{n}"                       # ids are never reused, even after a delete
        record["after"] = {"position": clean_position(event.after), "type": kind}
    else:
        if event.target not in aps:
            raise HTTPException(404, f"no AP {event.target}")
        record["target"] = event.target
        record["before"] = {"position": aps[event.target]["position"],
                            "type": aps[event.target].get("type", "ceiling")}
        if event.action == "move_ap":
            record["after"] = {"position": clean_position(event.after)}

    with open(events_path(plan), "a") as f:            # append-only: history is never rewritten
        f.write(json.dumps(record) + "\n")
    state = current_state(plan)
    state["last_event"] = record          # lets the page find the id of a new AP
    return state


@app.get("/api/plans/{plan}/reach/{ap_id}")
def reach(plan: str, ap_id: str):
    """The dots one AP reaches within 12 m, walking through the building (+4 m per wall)."""
    p = load_plan(plan)
    aps = {a["id"]: a for a in replay(p["base_aps"], read_events(plan))}
    if ap_id not in aps:
        raise HTTPException(404, f"no AP {ap_id}")
    grid = p["grid"]
    dist = task2.compute_signal_distances(grid, [aps[ap_id]])
    ok = dist <= task2.coverage_range
    return {"ap": ap_id, "dots": np.round(np.stack([grid["x"][ok], grid["y"][ok]], 1)).astype(int).tolist()}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="AP review app")
    ap.add_argument("--data", default=DATA_DIR, help="folder with <plan>_floor.json files")
    ap.add_argument("--dataset", default=DATASET_DIR, help="folder with <plan>_parts.json from task3.py")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    DATA_DIR = os.path.abspath(args.data)
    DATASET_DIR = os.path.abspath(args.dataset)
    if os.path.isfile(DATA_DIR):                       # a plan file was passed by mistake: use its folder
        DATA_DIR = os.path.dirname(DATA_DIR)
    print(f"Plans from {DATA_DIR}. Open http://127.0.0.1:{args.port}")
    uvicorn.run(app, host="127.0.0.1", port=args.port)