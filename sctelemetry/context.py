"""Debounced game context: what the player is doing (offline / loading / menu / on foot / EVA / pilot /
gunner / crew), in which vehicle and master mode.

A Python port of the OpenDeck plugin's context.js (contextOf, newEvents, ContextTracker) with two
additions: game.state GAME_STATE_LOADING -> "loading" and GAME_STATE_FRONT_END -> "menu". The crew role
known for a vehicle sticks while crew_role reads UNSPECIFIED for a few frames after taking a seat (same
rule as context.js and the Edge tile's parse.context_of). Times are unix seconds and injectable (`now`).
docs/telemetry/api-spec.md (snapshot.context, GET /api/context).
"""
import re

HOLD_S = 1.5          # a new context must be stable this long before it is committed
OFFLINE_HOLD_S = 5.0  # going offline waits longer: a bridge blip should not bounce clients
FAST_S = 2.0          # window after an enter/leave-seat event in which strong readings commit at once

MODES = ("offline", "loading", "menu", "onfoot", "eva", "pilot", "gunner", "crew")
SEATED = frozenset({"pilot", "gunner", "crew"})
IDLE = frozenset({"offline", "loading", "menu"})  # not in the game world: leaving one applies at once
VEHICLE_TYPES = {"SPACESHIP": "ship", "GROUND": "ground", "GRAVLEV": "gravlev", "BOAT": "boat"}
MASTER = {"NAVIGATION": "nav", "SCM": "scm", "STEALTH": "stealth"}
ROLE = {"PILOT": "pilot", "GUNNER": "gunner", "CREW": "crew"}
GAME_STATE = {"LOADING": "loading", "FRONT_END": "menu"}
FAST_EVENTS = frozenset({"ACTOR_ENTER_SEAT", "ACTOR_LEAVE_SEAT", "ACTOR_SPAWN", "ACTOR_RESPAWN", "ACTOR_DEAD",
                         "ACTOR_DOWNED"})
FAST_DIR = {"ACTOR_ENTER_SEAT": "seated"}  # other fast events point the window at non-seated readings
CLEAR_ROLE_EVENTS = frozenset({"ACTOR_LEAVE_SEAT", "ACTOR_SPAWN", "ACTOR_RESPAWN", "ACTOR_DEAD"})


def _ctx(mode, vehicle_type=None, ship=None, master=None) -> dict:
    return {"mode": mode, "vehicle_type": vehicle_type, "ship": ship, "master": master}


def _tail(v, prefix) -> str:
    return v[len(prefix):] if isinstance(v, str) and v.startswith(prefix) else ""


def _obj(v) -> bool:
    return isinstance(v, dict)


def strip_entity_id(s) -> str:
    """"TEST_Ship_100000000001" -> "TEST_Ship"."""
    return re.sub(r"_\d{6,}$", "", str(s or ""))  # 8-digit ids exist (CL 13461600)


def ship_class_of(vs: dict) -> str | None:
    """class_name, else the entity name without its id; letters, digits, _ and - only, <= 48 chars."""
    raw = vs.get("class_name") if isinstance(vs.get("class_name"), str) and vs.get("class_name") \
        else strip_entity_id(vs.get("name"))
    s = re.sub(r"[^A-Za-z0-9_-]", "", raw)[:48]
    return s or None


def key(c: dict | None) -> str:
    return f"{c['mode']}|{c['vehicle_type'] or ''}|{c['ship'] or ''}|{c['master'] or ''}" if c else ""


def context_of(frame, live: bool, memo: dict | None = None) -> dict:
    """One frame -> {ctx, strong, vehicle_name, role}. memo {role, vehicle_name}: the role carried from
    the previous call, kept while the same vehicle stays present. `strong` marks readings that may commit
    at once inside an enter/leave-seat window (weak: a vehicle with no crew role yet, or SEATED
    locomotion with no vehicle)."""
    memo = memo or {}
    if not live:
        return {"ctx": _ctx("offline"), "strong": True, "vehicle_name": "", "role": ""}
    gs = GAME_STATE.get(_tail(frame.get("game", {}).get("state") if _obj(frame) and _obj(frame.get("game"))
                              else None, "GAME_STATE_"))
    if gs:
        return {"ctx": _ctx(gs), "strong": True, "vehicle_name": "", "role": ""}
    if not _obj(frame) or not _obj(frame.get("actor")):
        return {"ctx": _ctx("loading"), "strong": True, "vehicle_name": "", "role": ""}
    st = frame["actor"].get("state") if _obj(frame["actor"].get("state")) else {}
    loco = _tail(st.get("locomotion"), "ACTOR_LOCOMOTION_STATE_")
    crew_role = ROLE.get(_tail(st.get("crew_role"), "ACTOR_CREW_ROLE_"), "")
    vs = frame["vehicle"]["state"] if _obj(frame.get("vehicle")) and _obj(frame["vehicle"].get("state")) else None
    turret = _obj(frame.get("turret"))
    if vs is not None or crew_role or turret:
        vehicle_name = str(vs.get("name") or vs.get("class_name") or "?") if vs is not None else ""
        role = "gunner" if turret else crew_role
        strong = bool(role)
        if not role and memo.get("role") and memo.get("vehicle_name") == vehicle_name:
            role = memo["role"]  # sticky: crew_role reads UNSPECIFIED for a few frames after taking a seat
        if not role:
            role = "crew"
        mm = vs.get("master_mode") if vs is not None else None
        ctx = _ctx(role,
                   VEHICLE_TYPES.get(_tail(vs.get("type"), "VEHICLE_TYPE_")) if vs is not None else None,
                   ship_class_of(vs) if vs is not None else None,
                   MASTER.get(_tail(mm.get("mode"), "VEHICLE_MASTER_MODE_")) if _obj(mm) else None)
        return {"ctx": ctx, "strong": strong, "vehicle_name": vehicle_name,
                "role": role if strong or role == memo.get("role") else ""}
    return {"ctx": _ctx("eva" if loco == "EVA" else "onfoot"), "strong": loco in ("EVA", "ON_FOOT"),
            "vehicle_name": "", "role": ""}


def new_events(events, last_id):
    """New bridge events (snapshot `events`: [{id, t, type}], newest first) since `last_id` ->
    (types without GAME_EVENT_TYPE_, new last_id). The first call only sets the baseline."""
    if not isinstance(events, list):
        return [], last_id
    ids = [e["id"] for e in events if isinstance(e, dict) and isinstance(e.get("id"), int)
           and not isinstance(e.get("id"), bool)]
    mx = max(ids + [0])
    if last_id is None or mx < last_id:
        return [], mx
    types = [re.sub(r"^GAME_EVENT_TYPE_", "", e["type"]) for e in events
             if isinstance(e, dict) and isinstance(e.get("id"), int) and e["id"] > last_id
             and isinstance(e.get("type"), str)]
    return types, mx


class ContextTracker:
    """Hysteresis around context_of. update() is cheap and idempotent; call it on every frame and on
    every read (staleness has no frame of its own)."""

    def __init__(self, hold_s=HOLD_S, fast_s=FAST_S, offline_hold_s=OFFLINE_HOLD_S):
        self.hold_s, self.fast_s, self.offline_hold_s = hold_s, fast_s, offline_hold_s
        self.reset()

    def reset(self):
        self.committed: dict | None = None
        self.committed_at = 0.0
        self.candidate: dict | None = None
        self.candidate_since = 0.0
        self.memo = {"role": "", "vehicle_name": ""}
        self.last_event_id = None
        self.fast_until = 0.0
        self.fast_dir = ""
        self.left_seat_until = 0.0

    def view(self) -> dict:
        """{mode, master, ship, vehicle_type, since}; offline with since null before the first update."""
        c = self.committed or _ctx("offline")
        return {**c, "since": round(self.committed_at, 3) if self.committed else None}

    def update(self, frame, live: bool, events=None, now: float = 0.0) -> dict:
        """-> {changed, context (view), previous (ctx or None)}."""
        types, self.last_event_id = new_events(events, self.last_event_id)
        for t in types:
            if t in FAST_EVENTS:
                self.fast_until, self.fast_dir = now + self.fast_s, FAST_DIR.get(t, "unseated")
            if t in CLEAR_ROLE_EVENTS:
                self.memo = {"role": "", "vehicle_name": ""}
            if t == "ACTOR_LEAVE_SEAT":
                self.left_seat_until = now + self.fast_s
        r = context_of(frame, live, self.memo)
        if r["vehicle_name"]:
            keep = self.memo["role"] if self.memo["vehicle_name"] == r["vehicle_name"] else ""
            self.memo = {"role": r["role"] or keep, "vehicle_name": r["vehicle_name"]}
        elif r["ctx"]["mode"] != "offline":
            self.memo = {"role": "", "vehicle_name": ""}
        cand, prev = r["ctx"], self.committed

        def commit():
            self.committed, self.committed_at, self.candidate = cand, now, None
            return {"changed": True, "context": self.view(), "previous": prev}

        def same():
            return {"changed": False, "context": self.view(), "previous": prev}

        if prev is None or prev["mode"] in IDLE:
            if key(cand) != key(prev):
                # offline/loading/menu -> anything applies at once, except going offline, which waits
                # out the hold (a bridge blip should not bounce every client)
                if prev is None or cand["mode"] != "offline":
                    return commit()
            else:
                self.candidate = None
                return same()
        if key(cand) == key(prev):
            self.candidate = None
            return same()
        # just left a seat: the lagging SEATED locomotion must not hold the context in the cockpit
        strong = r["strong"] or (now < self.left_seat_until and cand["mode"] not in SEATED)
        # fast path: one commit per event, in the event's direction, never to offline/loading/menu
        fast_ok = strong and now < self.fast_until and cand["mode"] not in IDLE \
            and (self.fast_dir == "seated") == (cand["mode"] in SEATED)
        if fast_ok:
            self.fast_until = 0.0
            return commit()
        if key(cand) != key(self.candidate):
            self.candidate, self.candidate_since = cand, now
        elif now - self.candidate_since >= (self.offline_hold_s if cand["mode"] == "offline" else self.hold_s):
            return commit()
        return same()
