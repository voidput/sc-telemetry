"""Missions, cooldowns, shard history, blueprint toasts, server health and earnings.

Everything here comes from Game.log, so it works with no telemetry stream at all. When the gRPC stream is
there, `public(frame=...)` overlays the tracked contract, and `on_balance()` turns wallet jumps into the
payout of a finished run (the balance itself is never stored or served).

Privacy: no player name, player id, address or coordinate is captured. The game's mission uuid is the join
key inside this module only; rows carry `key`, a short hash of it. History is kept under `.tmp/missions/`:
`runs.jsonl` (finished runs), `shards.json` (visits per shard), `blueprints.jsonl` (blueprint toasts).

Manual: `uv run python -m sctelemetry.missions import [--channel LIVE] [--sc-dir DIR]` reads `logbackups/`
and `Game.log` into the history (idempotent); `... status` prints the current payload.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import statistics
import sys
import time

from . import gamelog, paths, statsdb, stubs

STATE_DIR = stubs.ROOT / ".tmp" / "missions"
COOLDOWNS_DEFAULT = pathlib.Path(__file__).parent / "data" / "mission_cooldowns.default.json"
COOLDOWNS_USER = stubs.ROOT / ".tmp" / "mission-cooldowns.json"  # same shape, wins per contract

RESULTS = ("complete", "fail", "abandon", "withdrawn", "expired")
RECENT_CAP = 20
COOLDOWN_CAP = 8
COOLDOWN_SHOW_S = 3 * 3600      # a finished contract stays in the cooldown list this long
EXPIRED_GRACE_S = 300.0         # past its game-data time limit by this much with no end line: dropped
ACTIVE_MAX_S = 12 * 3600        # an accept with no end this old is dropped (crash, lost end line)
SHARED_WINDOW_S = 120.0         # "Contract Shared" this long before the accept = someone else's contract
OBSERVED_MIN_SAMPLES = 3        # end -> next accept gaps needed before "observed" is offered
SESSION_GAP_S = 30 * 60         # idle longer than this between runs = a new farm session
RATE_MIN_SPAN_S = 900           # aUEC/h needs at least this much session
PAYOUT_BEFORE_S, PAYOUT_AFTER_S = 5.0, 120.0  # a wallet jump this close to a completed run is its payout
EVENTS_CAP = 30
EVENT_TEXT_MAX = 70
SERIES_RAW_CAP = 4000           # wallet changes remembered per game session
SERIES_POINTS = 120             # points served (first, last and the extremes of each bucket survive)
WALLET_BURST_S = 2.0            # wallet deltas this close together are one income / spend event
RUNNING_LOG_AGE_S = 300.0       # Game.log untouched this long = the game is not running
CLOSED_LOG_AGE_S = 20.0         # no game process and the log quiet this long = the game was closed
HEALTH_WINDOW_S = 300.0
HEALTH_MIN_SAMPLES = 8
# game.debug network / server thresholds for health(). UNVERIFIED: no real frame has carried game.debug yet,
# so these are guesses kept modest (at most -15 each); the ping / loss ones match the alert rules
HEALTH_PING_MS = (200.0, 400.0)         # warn, bad
HEALTH_LOSS_PCT = (2.0, 5.0)
HEALTH_MAX_FRAME_MS = 250.0             # one server frame this long = a visible stall
VISITS_CAP = 50
REASON_MAX = 60

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}"
_RX = {
    "toast": re.compile(r'<SHUDEvent_OnNotification> Added notification "(?P<text>.*?)" \[\d+\] to queue\. '
                        r"New queue size: \d+, MissionId: \[(?P<mid>[^\]]*)\], ObjectiveId: \[(?P<oid>[^\]]*)\]"),
    "marker": re.compile(r"<CLocalMissionPhaseMarker::CreateMarker> Creating objective marker: "
                         rf"missionId \[(?P<mid>{_UUID})\], generator name \[(?P<gen>[^\]]*)\], "
                         r"contract \[(?P<contract>[^\]]*)\]"),
    # the player name after "Player:" is never captured
    "comms": re.compile(r"<CommsNotifications> SendCommsNotification \+?(?P<tags>\S+) .*?"
                        rf"Mission: \[(?P<mid>{_UUID})\]"),
    "end": re.compile(rf"<EndMission> Ending mission for player\. MissionId\[(?P<mid>{_UUID})\].*?"
                      r"CompletionType\[(?P<ct>\w+)\]"),
    "ended": re.compile(rf"<MissionEnded> .*?mission_id (?P<mid>{_UUID}) - mission_state MISSION_STATE_(?P<st>\w+)"),
    "upsert": re.compile(rf"<ObjectiveUpserted> .*?mission_id (?P<mid>{_UUID}) - objective_id (?P<oid>\S+) - "
                         r"state MISSION_OBJECTIVE_STATE_(?P<st>\w+)"),
    "inv": re.compile(r"<Player Inventory Request Complete> .*?Type\[(?P<type>\w+)\] Result\[(?P<res>\w+)\]"),
    # owner id only as "is it 0" (player-owned or not); the killer name and ids are never captured
    "vehicle": re.compile(r"<Vehicle Destroyed> Vehicle '(?P<ent>[^']+)' \[\d+\] class '(?P<cls>[^']+)' "
                          r"\(owner player \[(?P<owner>\d+)\].*?destroyed: reason \[(?P<reason>[^\]]*)\] "
                          r"level \[(?P<a>\d+)\] -> \[(?P<b>\d+)\]"),
    # Arena Commander / Star Marine match (address and party id are never captured)
    "match": re.compile(r"<Join Match> .*?type\[(?P<type>-?\d+)\]"),
    "pilot_end": re.compile(r"ClearDriver:.*?releasing control token for '(?P<ent>[A-Za-z][A-Za-z0-9_]*?_\d{6,})'"),
    "place": re.compile(r"<RequestLocationInventory> .*?Location\[(?P<place>[^\]]{1,60})\]"),
    # id of the shard's replication layer: kept only as a hash, to tell one instance of a shard from the next
    "node": re.compile(r"node_id=(?P<node>[0-9a-f]{8}-[0-9a-f-]{27})"),
    "telemetry": re.compile(r"\[sc\.game\.telemetry\.v1\.GameTelemetryService\]: (?P<addr>127\.0\.0\.1:\d+)"),
}
_PREFILTER = (("toast", "SHUDEvent_OnNotification"), ("marker", "CreateMarker>"), ("comms", "<CommsNotifications>"),
              ("end", "<EndMission>"), ("ended", "<MissionEnded>"), ("upsert", "<ObjectiveUpserted>"),
              ("inv", "Inventory Request Complete"), ("vehicle", "<Vehicle Destroyed>"), ("match", "<Join Match>"),
              ("place", "<RequestLocationInventory>"), ("pilot_end", "ClearDriver:"), ("node", "node_id="), ("telemetry", "GameTelemetryService]"))
_TOASTS = (("Contract Accepted:", "accept"), ("Contract Shared:", "shared"), ("New Objective:", "objective"),
           ("Received Blueprint:", "blueprint"), ("Standby, Local Emergency Services Are En Route", "death"))
_END_TYPES = {"complete": "complete", "fail": "fail", "abandon": "abandon", "deactivate": "withdrawn"}
_END_STATES = {"COMPLETED": "complete", "FAILED": "fail", "WITHDRAWN": "withdrawn", "EXPIRED": "expired"}
_MARKUP = re.compile(r"<[^>]{1,12}>")
_BP_TAG = re.compile(r"\[BP(?: [A-Za-z]+)?\]\s*")


def pretty_ea(code: str | None) -> str | None:
    """"EA_FreeFlight" -> "Free Flight", "EA_JerichoStation" -> "Jericho Station"."""
    if not code:
        return None
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", code.removeprefix("EA_").replace("_", " ")).strip()
    return words or None


def key_of(mission_id: str) -> str:
    """Opaque row id: stable for one mission, not reversible to the game's uuid."""
    return hashlib.sha1(mission_id.lower().encode()).hexdigest()[:12]


def _uint(v) -> int | None:
    """A proto uint32 / int64 from JSON (int64 arrives as a string) -> int >= 0, else None."""
    if isinstance(v, bool):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def contract_name(raw: str | None) -> str | None:
    """Contract definition codename without its trailing instance number."""
    return re.sub(r"_\d+$", "", raw) if raw else None


def clean_title(text: str) -> tuple[str, bool]:
    """Toast text after the kind prefix -> (display title, has a blueprint tag)."""
    t = _MARKUP.sub("", text).strip().rstrip(":").strip()
    bp = bool(_BP_TAG.search(t))
    return _BP_TAG.sub("", t).strip(), bp


def parse(line: str) -> dict | None:
    """One Game.log line -> {"kind", "t", ...} for the lines this module uses, else None. Pure."""
    for kind, needle in _PREFILTER:
        if needle in line:
            break
    else:
        return None
    line = line.rstrip("\r\n")
    m = gamelog._TS.match(line)
    t = gamelog.parse_ts(m["ts"]) if m else None
    g = _RX[kind].search(m["body"] if m else line)
    if not g:
        return None
    ev: dict = {"kind": kind, "t": t}
    if kind == "toast":
        text = g["text"]
        for prefix, sub in _TOASTS:
            if text.startswith(prefix):
                if sub == "death":
                    return {"kind": "death", "t": t}
                title, bp = clean_title(text[len(prefix):])
                if not title:
                    return None
                mid = g["mid"] if re.fullmatch(_UUID, g["mid"]) and g["mid"].strip("0-") else None
                return {"kind": sub, "t": t, "title": title, "blueprint": bp, "mid": mid}
        return None
    if kind == "marker":
        ev.update(mid=g["mid"], contract=contract_name(g["contract"]), generator=g["gen"] or None)
    elif kind == "comms":
        org = giver = typ = None
        for tag in g["tags"].lstrip("+").split(","):
            p = tag.split(".")
            if tag.startswith("Missions.Organization.") and len(p) >= 3:
                org = org or p[2]
                giver = p[3] if len(p) >= 4 else giver
            elif tag.startswith("Missions.MissionType.") and len(p) >= 3:
                typ = " ".join(p[2:])
        ev.update(mid=g["mid"], org=org, giver=giver, type=typ)
    elif kind == "end":
        ev.update(mid=g["mid"], result=_END_TYPES.get(g["ct"].lower(), "withdrawn"))
    elif kind == "ended":
        ev.update(mid=g["mid"], result=_END_STATES.get(g["st"], "withdrawn"))
    elif kind == "upsert":
        ev.update(mid=g["mid"], oid=g["oid"], state=g["st"])
    elif kind == "inv":
        ev.update(ok=g["res"] == "Succeed", type=g["type"])
    elif kind == "vehicle":
        sp = gamelog.split_entity(g["ent"])
        ev.update(cls=g["cls"], eid=sp[1] if sp else None, player_owned=g["owner"] != "0",
                  reason=g["reason"] or None, level=int(g["b"]))
    elif kind == "match":
        ev["type"] = int(g["type"])
    elif kind == "place":
        ev["place"] = g["place"]
    elif kind == "pilot_end":
        sp = gamelog.split_entity(g["ent"])
        ev["cls"] = sp[0] if sp else None
    elif kind == "node":
        if g["node"].startswith("00000000-0000-0000-0000"):
            return None                                    # the local client's own node
        ev["node"] = hashlib.sha1(g["node"].encode()).hexdigest()[:10]
    elif kind == "telemetry":
        ev["addr"] = g["addr"]
    return ev


# ---- persistence ---------------------------------------------------------------------------------------

class Store:
    """Finished runs, shard visits and blueprint toasts. `root=None` keeps everything in memory (tests,
    --mock). Appends are idempotent: replaying a Game.log from its start adds nothing twice."""

    def __init__(self, root: pathlib.Path | None = None):
        self.root = pathlib.Path(root) if root else None
        self.runs: dict[str, dict] = {}                # key -> run, insertion = file order
        self.shards: dict[str, list[float]] = {}       # shard -> visit times (join), ascending
        self.blueprints: list[dict] = []
        self._bp_seen: set[tuple] = set()
        self.version = 0
        self.db: statsdb.StatsDB | None = None         # analytics (stats.db); None in memory mode
        if self.root:
            self._load()
            try:
                self.db = statsdb.StatsDB(self.root / "stats.db")
                for r in self.runs.values():
                    self.db.run(r)
                for b in self.blueprints:
                    self.db.blueprint(b)
                self.db.maybe_commit(force=True)
            except Exception as e:  # noqa: BLE001 - analytics are optional
                print(f"[missions] stats db unavailable: {type(e).__name__}", file=sys.stderr, flush=True)
                self.db = None

    def _load(self):
        for rec in self._read_jsonl("runs.jsonl"):
            if isinstance(rec.get("key"), str):
                self.runs[rec["key"]] = rec            # a later line for one key wins (payout update)
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads((self.root / "shards.json").read_text(encoding="utf-8"))
            self.shards = {k: sorted(float(x) for x in v) for k, v in raw.items() if isinstance(v, list)}
        for rec in self._read_jsonl("blueprints.jsonl"):
            self._remember_bp(rec)

    def _read_jsonl(self, name):
        try:
            with (self.root / name).open(encoding="utf-8") as f:
                for line in f:
                    with contextlib.suppress(ValueError):
                        rec = json.loads(line)
                        if isinstance(rec, dict):
                            yield rec
        except OSError:
            return

    def _append(self, name, rec):
        if not self.root:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with (self.root / name).open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            print(f"[missions] cannot write {name}: {type(e).__name__}", file=sys.stderr, flush=True)

    def add_run(self, run: dict) -> dict:
        old = self.runs.get(run["key"])
        if old is not None:
            if run.get("auec") is None:
                run = {**run, "auec": old.get("auec")}  # a log replay never loses a measured payout
            if run == old:
                return old
        self.runs[run["key"]] = run
        self._append("runs.jsonl", run)
        if self.db:
            self.db.run(run)
        self.version += 1
        return run

    def add_visit(self, shard: str, t: float | None) -> None:
        if not shard or t is None:
            return
        v = self.shards.setdefault(shard, [])
        if any(abs(x - t) < 1.0 for x in v):
            return
        v.append(t)
        v.sort()
        del v[:-VISITS_CAP]
        self.version += 1
        if self.root:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                tmp = self.root / "shards.json.tmp"
                tmp.write_text(json.dumps(self.shards), encoding="utf-8")
                os.replace(tmp, self.root / "shards.json")
            except OSError as e:
                print(f"[missions] cannot write shards.json: {type(e).__name__}", file=sys.stderr, flush=True)

    def load_wallet(self, launch_t: float | None) -> dict | None:
        """Wallet sums of the game session that started at `launch_t`, if a bridge run saved them."""
        if not self.root or launch_t is None:
            return None
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            d = json.loads((self.root / "wallet-session.json").read_text(encoding="utf-8"))
            if abs(float(d["launch_t"]) - launch_t) < 1.0:
                return d
        return None

    def save_wallet(self, launch_t: float | None, wallet: dict) -> None:
        if not self.root or launch_t is None:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / "wallet-session.json.tmp"
            tmp.write_text(json.dumps({"launch_t": launch_t, **wallet}), encoding="utf-8")
            os.replace(tmp, self.root / "wallet-session.json")
        except OSError as e:
            print(f"[missions] cannot write wallet-session.json: {type(e).__name__}", file=sys.stderr, flush=True)

    def _remember_bp(self, rec) -> bool:
        sig = (rec.get("name"), rec.get("t"))
        if not isinstance(rec.get("name"), str) or sig in self._bp_seen:
            return False
        self._bp_seen.add(sig)
        self.blueprints.append(rec)
        return True

    def add_blueprint(self, rec: dict) -> None:
        if self._remember_bp(rec):
            self._append("blueprints.jsonl", rec)
            if self.db:
                self.db.blueprint(rec)
            self.version += 1


def downsample(points: list, limit: int = SERIES_POINTS) -> list:
    """Thin [[t, v], ...] to at most `limit` points: first, last, and each bucket's minimum and maximum."""
    if len(points) <= limit:
        return [list(p) for p in points]
    inner, buckets = points[1:-1], max(1, (limit - 2) // 2)
    size, out = len(inner) / buckets, [points[0]]
    for b in range(buckets):
        chunk = inner[int(b * size):int((b + 1) * size)]
        if chunk:
            lo, hi = min(chunk, key=lambda p: p[1]), max(chunk, key=lambda p: p[1])
            out += sorted({id(lo): lo, id(hi): hi}.values(), key=lambda p: p[0])
    return [list(p) for p in out + [points[-1]]]


CONTRACTS_FILE = "game-contracts.json"


def _config_cooldowns(path) -> dict:
    out: dict = {}
    with contextlib.suppress(OSError, ValueError, AttributeError):
        raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        for k, v in (raw.get("contracts") or {}).items():
            if isinstance(v, dict) and isinstance(v.get("cooldown_min"), (int, float)):
                out[k] = {"cooldown_min": float(v["cooldown_min"]), "basis": "config",
                          "latest_min": float(v["latest_min"]) if isinstance(v.get("latest_min"), (int, float))
                          else None}
    return out


def contracts_candidates(channel=None, override=None, root: pathlib.Path = stubs.ROOT) -> list[pathlib.Path]:
    """Ordered game-contracts.json candidates: the --gamedata directory, then .tmp/gamedata/<channel>/."""
    out = []
    if override:
        p = pathlib.Path(override).expanduser()
        out.append((p if p.is_dir() else p.parent) / CONTRACTS_FILE)
    out.append(root / ".tmp" / "gamedata" / str(channel or "LIVE").lower() / CONTRACTS_FILE)
    return out


def gamedata_cooldowns(paths_, build: str | None = None) -> tuple[dict, str | None]:
    """sc-gamedata `game-contracts` -> ({contract: cooldown entry}, source path). Minutes in the dataset:
    earliest = (personal cooldown - variation) + (respawn - variation), latest = both plus their variation.
    A dataset of another build than the installed one is not used."""
    def n(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0.0

    for p in paths_:
        try:
            d = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or not str(d.get("_schema", "")).startswith("game-contracts@"):
            continue
        if build and d.get("_build") and d["_build"] != build:
            print(f"[missions] {p}: build {d['_build']} is not the installed {build}; not used",
                  file=sys.stderr, flush=True)
            continue
        out: dict = {}
        for c in d.get("contracts") or []:
            name = c.get("debugName") if isinstance(c, dict) else None
            av = c.get("availability") if isinstance(c, dict) else None
            if not name or name in out or not isinstance(av, dict):
                continue
            rt, rv = n(c.get("respawnTime")), n(c.get("respawnTimeVariation"))
            pc, pv = (n(av.get("personalCooldownTime")), n(av.get("personalCooldownTimeVariation"))) \
                if av.get("hasPersonalCooldown") else (0.0, 0.0)
            ac, avv = n(av.get("abandonedCooldownTime")), n(av.get("abandonedCooldownTimeVariation"))
            e = {"basis": "gamedata", "cooldown_min": max(0.0, pc - pv) + max(0.0, rt - rv),
                 "latest_min": pc + pv + rt + rv,
                 "abandon_min": max(0.0, ac - avv) + max(0.0, rt - rv), "abandon_latest_min": ac + avv + rt + rv,
                 "once_only": bool(av.get("onceOnly")), "title": c.get("title") or None,
                 "limit_min": n(c.get("timeToComplete")) or None}
            if e["latest_min"] > 0 or e["limit_min"] or e["once_only"]:
                out[name] = e
        return out, str(p)
    return {}, None


def load_cooldowns(channel=None, gamedata=None, build: str | None = None) -> dict:
    """{contract: entry}. Timers come from the local game-contracts dataset, else the packaged file. A packaged
    cooldown_min (shortest gap seen in play) raises the dataset's theoretical earliest, never past its latest.
    The user's file wins for the two bounds. The dataset's other fields (limit, title, abandon) always stay."""
    out = _config_cooldowns(COOLDOWNS_DEFAULT)
    gd, src = gamedata_cooldowns(contracts_candidates(channel, gamedata), build)
    if src:
        print(f"[missions] {len(gd)} contract timers from {src}", file=sys.stderr, flush=True)
    for k, e in gd.items():
        if k in out:
            e = {**e, "cooldown_min": max(e["cooldown_min"], min(out[k]["cooldown_min"], e["latest_min"]))}
        out[k] = e
    for k, u in _config_cooldowns(COOLDOWNS_USER).items():
        e = {**out.get(k, {}), **{f: v for f, v in u.items() if v is not None}}
        if e.get("latest_min") is not None:
            e["latest_min"] = max(e["latest_min"], e["cooldown_min"])
        out[k] = e
    return out


# ---- state ---------------------------------------------------------------------------------------------

class MissionsState:
    """Fold of one Game.log (feed) plus the session events the tailer already parses (on_session_event)."""

    def __init__(self, store: Store | None = None, cooldowns: dict | None = None):
        self.store = store if store is not None else Store()
        self.cooldowns = cooldowns if cooldowns is not None else {}
        self.version = 0
        self.telemetry_addr: str | None = None   # "127.0.0.1:<port>" the game logged for its gRPC service
        self._bal: tuple[float, int] | None = None
        self.is_own_ship = None   # callable(entity id) -> bool, set by whoever knows the player's ships
        self.ship_name = None     # callable(class) -> display name | None (game data), optional
        self._dcs: collections.deque = collections.deque(maxlen=20)   # (t, cause, reason), unexpected only
        self._last_raw: str | None = None   # timestamp text of the newest log line seen
        self._stay: dict | None = None      # open shard stay {start, shard, kind}
        self._ses_meta = {"kind": "menu", "left": None, "end_reason": None}
        self._invb: list | None = None      # [minute, shard, ok, fail] being counted
        self._node_pend: tuple | None = None   # (t, fingerprint) seen while no stay could take it
        self._place: dict | None = None     # {start, place} last known location
        self.instance: dict | None = None   # what the stats db knows about this instance of the shard
        self._ship_acc: dict = {}
        self._ship_last: tuple | None = None
        self._ship_flush_t = 0.0
        self.launch_t = None
        self.reset()

    def reset(self):
        """New Game.log / new launch: nothing accepted, no shard. History (store) and disconnects stay."""
        if self.launch_t is not None:                      # the previous log ended without a goodbye
            self._close_records(self._last_t(), "log_end")
        self._last_raw = None
        self.active: dict[str, dict] = {}
        self.shard: str | None = None
        self.since: float | None = None
        self.session_blueprints: list[dict] = []
        self._shared: tuple[float | None, str] | None = None
        self._last_complete: tuple[float | None, str | None] = (None, None)
        self._inv: collections.deque = collections.deque(maxlen=600)  # (t, ok)
        self._last_dc_t: float | None = None
        # this game launch: counters, wallet sums (deltas only) and the event feed
        self.launch_t: float | None = None   # start of the current session (server connection)
        self.game_start: float | None = None  # start of the game launch
        self.arena: dict | None = None  # Arena Commander match in progress (not a PU shard)
        self.visit_missions = 0   # contracts accepted or ended since this join of the PU
        self.events: collections.deque = collections.deque(maxlen=EVENTS_CAP)
        self.counts = collections.Counter()
        self._shards_seen: set[str] = set()
        self._wallet = {"income": 0, "spent": 0, "first_t": None, "gaps": 0, "series": []}  # series: [t, net]
        self._bal = None
        self.version += 1

    def _event(self, t, kind: str, text: str, auec: int | None = None) -> None:
        if self.launch_t is None and t is not None:
            self.launch_t = t
        last = self.events[0] if self.events else None
        if (auec is not None and last and last["kind"] == kind and kind in ("income", "spend")
                and last["text"] == text and t is not None and last["t"] is not None
                and abs(t - last["t"]) <= WALLET_BURST_S):
            last["auec"] += auec                           # a burst of deltas reads as one line
            return
        self.events.appendleft({"t": t, "kind": kind, "text": text[:EVENT_TEXT_MAX], "auec": auec})
        self._session_write()

    # -- Game.log --

    def feed(self, line: str) -> None:
        if line[:3] == "<20":
            self._last_raw = line[1:25]
        ev = parse(line)
        if ev is not None:
            self.apply(ev)

    def on_session_event(self, ev: dict) -> None:
        """An event from gamelog.parse_line: shard joins/changes, disconnects, log restarts."""
        k, t = ev["kind"], gamelog.parse_ts(ev.get("ts"))
        if ev.get("ts") and k != "log_started":
            self._last_raw = ev["ts"]
        if k == "log_started":
            self.reset()
            self.game_start = t
            self._new_session(t)
        elif k == "shard" and self.arena is not None:
            self.arena["shard"] = ev.get("shard")          # a match server: no visit, not the PU shard
            self._stay_close(t, "hop")
            self._stay_open(ev.get("shard"), t, "arena")
            self.version += 1
        elif k == "loading" and str(ev.get("rules") or "").startswith("EA_"):
            if self.arena is None:
                self._enter_arena(t, None)
            self.arena.update(mode=ev["rules"], map=ev.get("system"))
            self._event(t, "arena", f"Arena Commander: {pretty_ea(ev['rules'])}"
                                    + (f" · {pretty_ea(self._arena_map(self.arena))}" if ev.get("system") else ""))
            self.version += 1
        elif k in ("join", "shard") and ev.get("shard") and ev["shard"] != self.shard:
            self.arena = None
            hop = self.shard is not None
            if not hop:
                self.visit_missions = 0                    # a new stay in the PU starts with nothing done
                self._new_session(t, "pu")                 # connecting to a server = a new session; a
                                                           # shard change inside the PU is not
            self._stay_close(t, "hop")
            self.shard, self.since = ev["shard"], t
            self._ses_meta.update(kind="pu", left=None, end_reason=None)
            self._stay_open(ev["shard"], t, "pu")
            self.store.add_visit(ev["shard"], t)
            self._shards_seen.add(ev["shard"])
            short = gamelog.parse_shard(ev["shard"])["shard_short"]
            self._event(t, "shard" if hop else "join", f"{'Moved to' if hop else 'Joined'} {short}")
            self.version += 1
        elif k == "loading" and ev.get("system") == "Main menu" and (self.shard or self.active or self.arena):
            self._leave_pu(t, "menu")
        elif k == "disconnect" and not ev["gamerules"].endswith("_Frontend"):
            if self._last_dc_t is not None and t is not None and abs(t - self._last_dc_t) < gamelog.DISCONNECT_DEDUP_S:
                return
            self._last_dc_t = t
            reason = ev["reason"] or "unknown"
            if not any(x in reason.lower() for x in gamelog.EXPECTED_DISCONNECT):
                self._dcs.append((t, ev["cause"], reason))
                self.counts["disconnects"] += 1
                if self.store.db:
                    self.store.db.disconnect(t, ev["cause"], reason,
                                             self.shard or (self.arena or {}).get("shard"),
                                             (self._place or {}).get("place"))
                self._event(t, "disconnect", f"Dropped ({ev['cause']}): {reason}")
                self._leave_pu(t, f"dropped {ev['cause']}")
            else:
                self._leave_pu(t, "left")

    # -- analytics records (stats.db) --

    def _last_t(self) -> float | None:
        return gamelog.parse_ts(self._last_raw)

    def _stay_open(self, shard, t, kind) -> None:
        if shard and t is not None:
            self._stay = {"start": t, "shard": shard, "kind": kind, "node": None}
            self.instance = None
            self._stay_write(t, None, True)
            p, self._node_pend = self._node_pend, None
            if p and p[0] is not None and 0 <= t - p[0] <= 5:
                self._node_set(p[1])                       # the node line came just before the shard line

    def _stay_write(self, end, reason, open_) -> None:
        s, db = self._stay, self.store.db
        if s and db:
            db.stay(s["start"], self.launch_t, s["shard"], s["kind"], end, reason, open_, s.get("node"))

    def _node_set(self, node: str) -> None:
        s, db = self._stay, self.store.db
        if not s or s.get("node"):
            return
        s["node"] = node
        if db:
            if s["kind"] == "pu":
                self.instance = db.instance(s["shard"], node, s["start"])
            self._stay_write(self._last_t(), None, True)
        self.version += 1

    def _place_set(self, place: str | None, t) -> None:
        """Last known location (where you last opened a location inventory). None closes it."""
        cur, db = self._place, self.store.db
        if cur and cur["place"] == place:
            return
        end = t if t is not None else self._last_t()
        if cur and db:
            db.place(cur["start"], cur["shard"], cur["place"], end)
        self._place = {"start": t, "place": place, "shard": self.shard} if place and t is not None else None
        if self._place and db:
            db.place(t, self.shard, place, None)

    def _stay_close(self, t, reason) -> None:
        if self._stay:
            self._inv_flush()
            self._place_set(None, t)
            self.instance = None
            self._stay_write(t if t is not None else self._last_t(), reason, False)
            self._stay = None

    def _session_write(self, open_: bool = True, end: float | None = None) -> None:
        db = self.store.db
        if not db or self.launch_t is None:
            return
        w, c, m = self._wallet, self.counts, self._ses_meta
        sampled = w["first_t"] is not None
        db.session(self.launch_t, game_start=self.game_start, kind=m["kind"],
                   end=end if end is not None else self._last_t(), left=m["left"], end_reason=m["end_reason"],
                   income=w["income"] if sampled else None, spent=w["spent"] if sampled else None,
                   accepted=c["accepted"], complete=c["complete"], fail=c["fail"], abandon=c["abandon"],
                   disconnects=c["disconnects"], deaths=c["deaths"], ships_lost=c["ships_lost"],
                   blueprints=len(self.session_blueprints), open=int(open_))

    def _close_records(self, t, reason) -> None:
        """The session is over (new connection, new log): final rows for it and its open stay."""
        self._stay_close(t, reason)
        if self._ses_meta["left"] is None and self._ses_meta["kind"] != "menu":
            self._ses_meta.update(left=t, end_reason=reason)
        self._session_write(open_=False, end=t)

    def _inv_count(self, t, ok: bool) -> None:
        if t is None or not self.store.db:
            return
        key = (int(t // 60), self.shard or (self.arena or {}).get("shard") or "")
        if self._invb is None or (self._invb[0], self._invb[1]) != key:
            self._inv_flush()
            self._invb = [key[0], key[1], 0, 0, (self._place or {}).get("place")]
        self._invb[2 if ok else 3] += 1

    def _inv_flush(self) -> None:
        if self._invb and self.store.db:
            self.store.db.inv_minute(*self._invb)
        self._invb = None

    def on_ship(self, cls: str | None, role: str | None, now: float, seat: str | None = None) -> None:
        """Live only: time spent in a ship class per seat and role, summed per day."""
        prev, self._ship_last = self._ship_last, (now, cls, role, seat)
        if prev and prev[1] and 0 < now - prev[0] <= 5:
            k = (time.strftime("%Y-%m-%d", time.localtime(prev[0])), prev[1], prev[2], prev[3])
            self._ship_acc[k] = self._ship_acc.get(k, 0.0) + (now - prev[0])
        self._heartbeat(now)

    def _heartbeat(self, now: float) -> None:
        """At most once a minute: ship seconds, and fresh end times for the open session and stay."""
        if now - self._ship_flush_t < 60 or not self.store.db:
            return
        for (day, c, r, seat), sec in self._ship_acc.items():
            self.store.db.ship_seconds(day, c, r, seat, sec)
        self._ship_acc, self._ship_flush_t = {}, now
        if self._stay:
            self._stay_write(self._last_t(), None, True)
        self._session_write()

    def finish(self) -> None:
        """End of an import or of the bridge: write what is still open and commit."""
        self._inv_flush()
        if self._stay:
            self._stay_write(self._last_t(), None, True)
        self._session_write()
        if self.store.db:
            self.store.db.maybe_commit(force=True)

    def _leave_pu(self, t=None, reason: str | None = None) -> None:
        """Back at the menu / disconnected: no shard, and nothing is in progress any more. Open contracts
        are dropped without a run (no cooldown, no result). If the game still has one after a rejoin it
        logs its markers again and the row comes back. A shard change inside the PU does not come here."""
        self._stay_close(t, reason)
        if (self.shard or self.arena) and self._ses_meta["left"] is None:
            self._ses_meta.update(left=t if t is not None else self._last_t(), end_reason=reason)
            self._session_write()
        self.shard, self.since = None, None
        self.active.clear()
        self.arena = None
        self.version += 1

    def _new_session(self, t, kind: str = "menu") -> None:
        """Session = one connection to a server (a PU join or an Arena Commander match), or the time at
        the menu before the first one. Counters, wallet sums and the event feed start again."""
        if self.launch_t is not None and t is not None:
            self._close_records(t, self._ses_meta["end_reason"] or "new connection")
        self._ses_meta = {"kind": kind, "left": None, "end_reason": None}
        self.launch_t = t
        self.session_blueprints = []
        self.events.clear()
        self.counts = collections.Counter()
        self._shards_seen = set()
        self._wallet = {"income": 0, "spent": 0, "first_t": None, "gaps": 0, "series": []}
        saved = self.store.load_wallet(t)  # same session, earlier bridge run: sums go on (deltas only)
        if saved:
            self._wallet.update({k: saved[k] for k in self._wallet if k in saved})
        self.version += 1

    def _enter_arena(self, t, match_type) -> None:
        self._leave_pu(t, "arena")
        self._new_session(t, "arena")
        self.arena = {"mode": None, "map": None, "since": t, "match_type": match_type, "shard": None,
                      "deaths": 0, "ships_lost": 0}

    def _mission(self, mid: str, t: float | None) -> dict:
        m = self.active.get(mid)
        if m is None:
            m = self.active[mid] = {"key": key_of(mid), "title": None, "type": None, "giver": None,
                                    "contract": None, "accepted": t, "shared": False, "blueprint": False,
                                    "objective": None, "objectives": {}, "shard": self.shard}
        return m

    def apply(self, ev: dict) -> None:
        k, t = ev["kind"], ev.get("t")
        if k == "telemetry":
            self.telemetry_addr = ev["addr"]
        elif k == "node":
            if self._stay and not self._stay.get("node"):
                self._node_set(ev["node"])
            elif not self._stay or self._stay["node"] != ev["node"]:
                self._node_pend = (t, ev["node"])
        elif k == "pilot_end":
            if self.store.db:
                self.store.db.ship_use(t, ev["cls"])       # one flight as pilot (durations are live only)
        elif k == "place":
            if self.shard:
                self._place_set(ev["place"], t)
        elif k == "match":
            self._enter_arena(t, ev["type"])
        elif k == "inv":
            self._inv.append((t, ev["ok"]))
            self._inv_count(t, ev["ok"])
        elif k == "shared":
            self._shared = (t, ev["title"])
        elif k == "blueprint":
            lt, lkey = self._last_complete
            near = lkey if lt is not None and t is not None and 0 <= t - lt <= 60 else None
            rec = {"name": ev["title"], "t": t, "key": near}
            if rec not in self.session_blueprints:
                self.session_blueprints.append(rec)
                self._event(t, "blueprint", f"Blueprint: {ev['title']}")
            self.store.add_blueprint(rec)
        elif k == "vehicle":
            if not (ev["eid"] and self.is_own_ship and self.is_own_ship(ev["eid"])):
                return
            name = (self.ship_name(ev["cls"]) if self.ship_name else None) or gamelog.display_class(ev["cls"]) \
                or ev["cls"]
            gone = ev["level"] >= 2
            self.counts["ships_lost" if gone else "ships_disabled"] += 1
            if gone and self.arena is not None:
                self.arena["ships_lost"] += 1
            why = f" ({ev['reason'].lower()})" if ev["reason"] else ""
            self._event(t, "ship", f"Ship {'destroyed' if gone else 'disabled'}: {name}{why}")
        elif k == "death":
            self.counts["deaths"] += 1
            if self.arena is not None:
                self.arena["deaths"] += 1
            self._event(t, "death", "Died, respawn pending")
        elif k == "accept" and ev["mid"]:
            if ev["mid"] not in self.active or self.active[ev["mid"]]["title"] is None:
                self.counts["accepted"] += 1
                self.visit_missions += 1
                self._event(t, "accept", f"Accepted: {ev['title']}")
            m = self._mission(ev["mid"], t)
            m.update(title=ev["title"], blueprint=m["blueprint"] or ev["blueprint"])
            sh = self._shared
            if sh and sh[1] == ev["title"] and (t is None or sh[0] is None or 0 <= t - sh[0] <= SHARED_WINDOW_S):
                m["shared"], self._shared = True, None
        elif k == "marker":
            m = self._mission(ev["mid"], t)
            m["contract"] = m["contract"] or ev["contract"]
        elif k == "comms":
            m = self._mission(ev["mid"], t)
            m.update(type=m["type"] or ev["type"], giver=m["giver"] or ev["giver"] or ev["org"])
        elif k == "objective" and ev["mid"] in self.active:
            self.active[ev["mid"]]["objective"] = ev["title"]
        elif k == "upsert" and ev["mid"] in self.active:
            if not ev["oid"].startswith("phase_"):
                self.active[ev["mid"]]["objectives"][ev["oid"]] = ev["state"]
        elif k in ("end", "ended"):
            m = self.active.pop(ev["mid"], None)
            if m is None:
                # the second end line of a pair refines "withdrawn" (Deactivate) to "expired"
                run = self.store.runs.get(key_of(ev["mid"]))
                if k == "ended" and run and run["result"] == "withdrawn" and ev["result"] == "expired":
                    self.store.add_run({**run, "result": "expired"})
                return
            acc = m["accepted"]
            run = {"key": m["key"], "contract": m["contract"], "title": m["title"] or m["contract"],
                   "type": m["type"], "accepted": acc, "ended": t,
                   "dur_s": round(t - acc, 1) if t is not None and acc is not None else None,
                   "result": ev["result"], "shard": m["shard"], "end_shard": self.shard,
                   "shared": m["shared"], "auec": None}
            self.store.add_run(run)
            self.counts[ev["result"]] += 1
            self.visit_missions += 1
            self._event(t, "end", f"{ev['result'].capitalize()}: {run['title'] or 'Contract'}")
            if ev["result"] == "complete":
                self._last_complete = (t, m["key"])
        else:
            return
        self.version += 1

    # -- wallet (gRPC only) --

    def on_balance(self, balance: int, now: float | None = None) -> int | None:
        """A wallet sample from the telemetry stream. A positive jump close to a completed run becomes that
        run's payout; returns the credited amount. Only the delta is kept, never the balance."""
        now = time.time() if now is None else now
        if balance <= 0:
            return None                                    # an unset field reads 0: never a sample
        prev, self._bal = self._bal, (now, balance)
        w = self._wallet
        if prev is None:                                   # first sample of this bridge run: no jump
            if w["first_t"] is None:
                w["first_t"] = now
            else:
                w["gaps"] += 1                             # restored sums: changes while down are unknown
            return None
        if w["first_t"] is None:                           # new connection, same bridge run: sampled from here
            w["first_t"] = now
        # a pause in the samples (the field can be absent for a while) loses nothing: the next sample
        # still carries the whole change
        delta = balance - prev[1]
        if delta == 0:
            return None
        self.version += 1
        w["spent" if delta < 0 else "income"] += abs(delta)
        net, ser = w["income"] - w["spent"], w["series"]
        if not ser:
            ser.append([round(prev[0], 1), net - delta])
        if len(ser) > 1 and now - ser[-1][0] <= WALLET_BURST_S:
            ser[-1][1] = net                               # a burst is one step
        else:
            ser.append([round(now, 1), net])
        del ser[1:len(ser) - SERIES_RAW_CAP]
        self.store.save_wallet(self.launch_t, w)
        if delta < 0:
            self._event(now, "spend", "Spent", -delta)
            return None
        # the latest completed run the jump can belong to; an older run whose own jump was missed (bridge
        # not running then) must not take it. Each run is credited once.
        best = None
        for run in self.store.runs.values():
            end = run.get("ended")
            if (run["result"] == "complete" and not run.get("shared") and end is not None
                    and end - PAYOUT_BEFORE_S <= now <= end + PAYOUT_AFTER_S
                    and (best is None or end > best["ended"])):
                best = run
        if best is None or best.get("auec") is not None:
            self._event(now, "income", "Income", delta)
            return None
        self.store.add_run({**best, "auec": delta})
        self._event(now, "income", f"Payout: {best.get('title') or 'contract'}", delta)
        return delta

    # -- views --

    def _runs(self) -> list[dict]:
        return sorted((r for r in self.store.runs.values() if r.get("ended") is not None),
                      key=lambda r: r["ended"])

    def _typical(self, runs) -> dict:
        by: dict[str, list[int]] = {}
        for r in runs:
            if r.get("auec") and r.get("contract"):
                by.setdefault(r["contract"], []).append(r["auec"])
        return {c: {"typical": int(statistics.median(v)), "measured": len(v)} for c, v in by.items()}

    def _observed_gap(self, runs, contract) -> float | None:
        mine = [r for r in runs if r.get("contract") == contract and not r.get("shared")
                and r.get("accepted") is not None]
        gaps = [b["accepted"] - a["ended"] for a, b in zip(mine, mine[1:]) if b["accepted"] > a["ended"]]
        return min(gaps) if len(gaps) >= OBSERVED_MIN_SAMPLES else None

    def _cooldowns(self, runs, now) -> list[dict]:
        last: dict[str, dict] = {}
        for r in runs:
            if r.get("contract") and not r.get("shared"):
                last[r["contract"]] = r
        running = {m["contract"] for m in self.active.values() if m["contract"]}
        out = []
        for c, r in last.items():
            if c in running:
                continue
            cfg, due, latest, basis = self.cooldowns.get(c), None, None, "none"
            if cfg and cfg.get("once_only") and r["result"] == "complete":
                continue                                   # done for good: nothing comes back
            if cfg:
                lo, hi = cfg["cooldown_min"], cfg.get("latest_min")
                if r["result"] == "abandon" and cfg.get("abandon_latest_min") is not None:
                    lo, hi = cfg["abandon_min"], cfg["abandon_latest_min"]
                due = r["ended"] + lo * 60
                latest = r["ended"] + (hi if hi is not None else lo) * 60
                basis = cfg.get("basis", "config")
            elif (gap := self._observed_gap(runs, c)) is not None:
                due, basis = r["ended"] + gap, "observed"
            if now - max(r["ended"], latest or due or 0) > COOLDOWN_SHOW_S:
                continue
            out.append({"key": r["key"], "contract": c, "title": r.get("title") or c, "last_end": r["ended"],
                        "result": r["result"], "due": due, "latest": latest, "basis": basis})
        out.sort(key=lambda x: (x["due"] is None, x["due"] or -x["last_end"]))
        return out[:COOLDOWN_CAP]

    def _earnings(self, runs, typical, now) -> dict:
        own = [r for r in runs if not r.get("shared")]

        def value(r):                                      # None = completed, payout unknown
            if r["result"] != "complete":
                return 0
            return r.get("auec") or (typical.get(r.get("contract")) or {}).get("typical")

        def total(rs):                                     # (earned | None while nothing is known, partial)
            vals = [value(r) for r in rs]
            known = [v for v in vals if v]
            return (sum(known) if known else None), bool(known) and any(v is None for v in vals)

        midnight = dt.datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        today = [r for r in own if r["ended"] >= midnight]
        chain: list[dict] = []
        for r in reversed(own):                            # newest back while the idle gap stays short
            nxt = chain[-1].get("accepted") if chain else None
            ref = nxt if nxt is not None else (now if not chain else chain[-1]["ended"])
            if ref - r["ended"] > SESSION_GAP_S and not (not chain and self.active):
                break
            chain.append(r)
        session = None
        if chain:
            start = min(r.get("accepted") or r["ended"] for r in chain)
            span = chain[0]["ended"] - start
            earned, partial = total(chain)
            session = {"runs": len(chain), "earned": earned, "partial": partial, "start": start,
                       "rate_h": round(earned / span * 3600) if span >= RATE_MIN_SPAN_S and earned else None}
        t_earned, t_partial = total(today)
        return {"unit": "aUEC", "session": session,
                "today": {"runs": len(today), "earned": t_earned, "partial": t_partial},
                "per_contract": typical}

    def health(self, now: float, hub_down: bool = False, server_fps: float | None = None,
               net: dict | None = None) -> dict:
        """Heuristic from what the client logs: share of failed inventory requests in the last 5 minutes,
        unexpected disconnects in the last hour, the backend hub link. It describes now; it predicts nothing.
        `net`: from game.debug (see debug_net()): ping_ms, packet_loss_percent, server_max_frame_time_ms,
        server_hitch_count; a missing value never lowers the score."""
        net = net or {}
        inv = [ok for t, ok in self._inv if t is not None and now - t <= HEALTH_WINDOW_S]
        pct = round(100.0 * inv.count(False) / len(inv), 1) if inv else 0.0
        dcs = [d for d in self._dcs if d[0] is not None and now - d[0] <= 3600]
        last = self._dcs[-1] if self._dcs else None
        score, reasons = 100.0, []
        if len(inv) >= HEALTH_MIN_SAMPLES and pct >= 5:
            score -= min(60.0, pct * 2.5)
            reasons.append(f"inventory {pct:g}% failed (5 min, {len(inv)} requests)")
        if hub_down:
            score -= 20
            reasons.append("backend hub link down")
        if dcs:
            recent = any(now - d[0] <= 600 for d in dcs)
            score -= (25 if recent else 0) + 10 * min(3, len(dcs))
            reasons.append(f"{len(dcs)} dropped connection{'s' if len(dcs) != 1 else ''} in the last hour")
        if server_fps is not None and server_fps < 10:
            score -= 30 if server_fps < 5 else 15
            reasons.append(f"server at {server_fps:.0f} fps")
        # game.debug reasons below are UNVERIFIED against a real frame (see HEALTH_PING_MS)
        ping, loss, mft = (net.get(k) for k in ("ping_ms", "packet_loss_percent", "server_max_frame_time_ms"))
        if ping is not None and ping >= HEALTH_PING_MS[0]:
            score -= 15 if ping >= HEALTH_PING_MS[1] else 8
            reasons.append(f"ping {ping:.0f} ms")
        if loss is not None and loss >= HEALTH_LOSS_PCT[0]:
            score -= 15 if loss >= HEALTH_LOSS_PCT[1] else 8
            reasons.append(f"packet loss {loss:g}%")
        if mft is not None and mft >= HEALTH_MAX_FRAME_MS:
            score -= 8
            reasons.append(f"server frame up to {mft:.0f} ms")
        score = max(0.0, score)
        if self.shard is None and not dcs:
            level = "unknown"                              # not on a server: nothing to judge
        else:
            level = "bad" if score < 50 else "degraded" if score < 80 else "ok"  # ok = nothing bad logged
        out = {"level": level, "score": round(score), "reasons": [r[:REASON_MAX] for r in reasons[:3]],
               "inventory_fail_pct": pct, "inventory_requests": len(inv), "disconnects_1h": len(dcs),
               "last_disconnect": {"t": last[0], "code": last[1], "reason": last[2][:REASON_MAX]} if last else None}
        if server_fps is not None:
            out["server_fps"] = round(server_fps, 1)
        # hitch_count: shown, not scored (whether the game counts per window or since start is unknown)
        for k, v in net.items():
            if v is not None:
                out[k] = round(v, 1) if isinstance(v, float) else v
        return out

    @staticmethod
    def debug_net(game: dict) -> dict:
        """game.debug.network / .server values for health(); absent or not a number -> left out."""
        dbg = game.get("debug") if isinstance(game.get("debug"), dict) else {}
        nw = dbg.get("network") if isinstance(dbg.get("network"), dict) else {}
        sv = dbg.get("server") if isinstance(dbg.get("server"), dict) else {}
        out = {}
        for k, src, key, kind in (("ping_ms", nw, "ping_ms", float),
                                  ("packet_loss_percent", nw, "packet_loss_percent", float),
                                  ("server_max_frame_time_ms", sv, "max_frame_time_ms", float),
                                  ("server_hitch_count", sv, "hitch_count", int)):
            v = src.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                # proto3 prints an unset float as 0: a 0 ping means "no value", not a perfect link
                if not (k == "ping_ms" and v == 0):
                    out[k] = kind(v)
        return out

    @staticmethod
    def _arena_map(a: dict) -> str | None:
        """5.0 names the map "EA_JerichoStation_FreeFlight": the mode suffix is not part of the map."""
        m, mode = a.get("map"), (a.get("mode") or "").removeprefix("EA_")
        return m.removesuffix("_" + mode) if m and mode else m

    def _arena(self) -> dict | None:
        """Arena Commander match in progress, else None. The log carries no score, kills, wave or player
        count for the local player, so those stay None."""
        a = self.arena
        if a is None:
            return None
        return {"mode": a["mode"], "mode_name": pretty_ea(a["mode"]), "map": a["map"],
                "map_name": pretty_ea(self._arena_map(a)), "since": a["since"], "match_type": a["match_type"],
                "shard_short": gamelog.parse_shard(a["shard"])["shard_short"],
                "deaths": a["deaths"], "ships_lost": a["ships_lost"],
                "kills": None, "score": None, "wave": None, "round": None, "players": None}

    @staticmethod
    def game_running(log_age_s, game_up=None, live=False) -> bool:
        """A live frame or a game process says yes; no process (and a quiet log) says no; where the
        process cannot be seen, a log written in the last RUNNING_LOG_AGE_S says yes."""
        if live or log_age_s is None:
            return True
        if game_up is not None:
            return bool(game_up) or log_age_s <= CLOSED_LOG_AGE_S
        return log_age_s <= RUNNING_LOG_AGE_S

    def _session(self, runs, now, log_age_s, show_balance=False, running=None) -> dict | None:
        start = self.launch_t
        if start is None:
            return None
        if running is None:
            running = self.game_running(log_age_s)
        w, c = self._wallet, self.counts
        sampled = w["first_t"] is not None
        mine = [r["auec"] for r in runs if r["ended"] >= start and r.get("auec")]
        series = downsample(w["series"])
        if series and running and now > series[-1][0]:
            series.append([round(now, 1), series[-1][1]])
        return {
            "start": start, "game_start": self.game_start, "running": running,
            "play_s": round(max(0.0, (now if running else now - (log_age_s or 0)) - start)),
            "wallet": {"net": w["income"] - w["spent"] if sampled else None,
                       "income": w["income"] if sampled else None, "spent": w["spent"] if sampled else None,
                       "partial": not sampled or w["gaps"] > 0 or w["first_t"] - start > 180,
                       "series": series,
                       # opt-in (--show-balance): the last sampled wallet, from memory only, never stored
                       **({"balance": self._bal[1] if self._bal else None} if show_balance else {})},
            "missions": {"accepted": c["accepted"], "complete": c["complete"], "fail": c["fail"],
                         "abandon": c["abandon"]},
            "mission_income": sum(mine) if mine else None,
            "shards": len(self._shards_seen), "disconnects": c["disconnects"], "deaths": c["deaths"],
            "blueprints": len(self.session_blueprints),
            "ships_lost": c["ships_lost"], "ships_disabled": c["ships_disabled"],
            "events": [dict(e) for e in self.events],
        }

    def public(self, now: float | None = None, frame: dict | None = None, session: dict | None = None,
               log_age_s: float | None = None, show_balance: bool = False,
               game_up: bool | None = None) -> dict:
        """The /api/missions payload. `frame`: a live telemetry frame or None; `session`: gamelog session;
        `game_up`: is the game process alive (None = cannot tell, the log age decides)."""
        self._heartbeat(time.time())
        now = time.time() if now is None else now
        running = self.game_running(log_age_s, game_up, live=frame is not None)
        if not running and (self.shard or self.arena or self.active):
            # closed from inside a server: the log just stops, no leave line. The visit ended at its last line.
            self._leave_pu(self._last_t(), "game closed")
            self.finish()
        for mid in [k for k, m in self.active.items() if m["accepted"] is not None
                    and (now - m["accepted"] > ACTIVE_MAX_S
                         or ((exp := self._expires(m)) is not None and now > exp + EXPIRED_GRACE_S))]:
            del self.active[mid]                           # lost end line: the time limit is the backstop
        runs = self._runs()
        typical = self._typical(runs)
        game = (frame or {}).get("game") if isinstance((frame or {}).get("game"), dict) else {}
        dbg = game.get("debug") if isinstance(game.get("debug"), dict) else {}
        gshard = dbg.get("shard_id")                       # proto: GameDebugInfo.shard_id (game.debug)
        shard = self.shard or (gshard if isinstance(gshard, str) and gshard.strip() else None)
        fps = (dbg.get("server") or {}).get("fps") if isinstance(dbg.get("server"), dict) else None
        fps = float(fps) if isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 0 else None
        info = gamelog.parse_shard(shard)
        visits = [v for v in self.store.shards.get(shard or "", []) if self.since is None or v < self.since - 1.0]
        active = []
        for m in sorted(self.active.values(), key=lambda m: m["accepted"] or 0, reverse=True):
            obj = m["objectives"]
            gd_title = (self.cooldowns.get(m["contract"] or "") or {}).get("title")
            active.append({"key": m["key"], "title": m["title"] or gd_title or m["contract"] or "Contract",
                           "type": m["type"],
                           "giver": m["giver"], "contract": m["contract"], "accepted": m["accepted"],
                           "shared": m["shared"], "tracked": False, "objective": m["objective"],
                           "objectives_done": sum(1 for s in obj.values() if s == "COMPLETED") if obj else None,
                           "objectives_total": len(obj) or None, "blueprint": m["blueprint"],
                           "expires": self._expires(m)})
        tracked = self._overlay_tracked(active, frame)
        bps = self.session_blueprints
        paid: dict[str, list[str]] = {}          # run key -> blueprints received right after it completed
        for b in self.store.blueprints:
            if b.get("key") and b.get("name") and b["name"] not in paid.setdefault(b["key"], []):
                paid[b["key"]].append(b["name"])
        return {
            "available": True, "now": round(now, 3),
            "source": {"gamelog": True, "grpc": frame is not None,
                       "log_age_s": round(log_age_s, 1) if log_age_s is not None else None},
            "server": {
                "shard": shard, "shard_short": info["shard_short"], "region": info["region_name"],
                "channel": (session or {}).get("channel"), "since": self.since,
                "seen_before": bool(visits), "visits": len(visits) + (1 if shard else 0),
                "first_seen": visits[0] if visits else (self.since if shard else None),
                "last_seen": visits[-1] if visits else None,
                "missions_this_visit": self.visit_missions if shard else 0,
                # this instance of the shard: replaced = it is not the one you were on last time
                "instance": dict(self.instance) if shard and self.instance else None,
                "place": (self._place or {}).get("place") if shard else None,
                "missions_done_here": sum(1 for r in runs if shard and r.get("end_shard") == shard
                                          and r["result"] == "complete"),
                "health": self.health(now, hub_down=(session or {}).get("hub") == "down", server_fps=fps,
                                      net=self.debug_net(game)),
            },
            "active": active,
            "tracked_contract": tracked,
            "cooldowns": self._cooldowns(runs, now),
            "recent": [{"key": r["key"], "title": r.get("title"), "contract": r.get("contract"),
                        "accepted": r.get("accepted"), "ended": r["ended"], "dur_s": r.get("dur_s"),
                        "result": r["result"], "shard": r.get("end_shard") or r.get("shard"),
                        "shard_short": gamelog.parse_shard(r.get("end_shard") or r.get("shard"))["shard_short"],
                        "shared": bool(r.get("shared")), "blueprints": paid.get(r["key"], []),
                        "auec": r.get("auec")} for r in reversed(runs[-RECENT_CAP:])],
            "blueprints": {"session": [{"name": b["name"], "t": b["t"],
                                        "contract": (self.store.runs.get(b.get("key") or "") or {}).get("contract")}
                                       for b in reversed(bps[-20:])],
                           "total_session": len(bps), "total_known": len(self.store.blueprints),
                           "codex": {"available": False}},
            "earnings": self._earnings(runs, typical, now),
            "session": self._session(runs, now, log_age_s, show_balance, running),
            "arena": self._arena(),
        }

    def _expires(self, m: dict) -> float | None:
        """Accept time + the contract's time limit from game data (None = no limit known)."""
        lim = (self.cooldowns.get(m["contract"] or "") or {}).get("limit_min")
        return m["accepted"] + lim * 60 if lim and m["accepted"] is not None else None

    @staticmethod
    def _overlay_tracked(active: list[dict], frame: dict | None) -> dict:
        """gRPC `actor.state.tracked_contract`: marks the tracked row, fills what the log cannot give and
        returns the top-level `tracked_contract` summary. Per row `tracked` is three-valued: True = this
        row is the one the details name, False = nothing is tracked or the details name another contract,
        None = the game tracks a contract but sends no details (often only `revision`), so no row can be
        matched. Game.log has no track / untrack line, so the frame is the only source."""
        out = {"present": False, "has_details": False, "title": None, "objective": None,
               "objectives_completed": None, "objectives_total": None, "ends_at_unix_ms": None}
        try:
            tc = frame["actor"]["state"]["tracked_contract"]
        except (KeyError, TypeError):
            return out
        if not isinstance(tc, dict):
            return out
        out["present"] = True
        d = tc.get("details")
        if not isinstance(d, dict):
            for a in active:                               # one active mission is still no proof: no guess
                a["tracked"] = None
            return out
        out["has_details"] = True
        title = d.get("title") if isinstance(d.get("title"), str) and d["title"].strip() else None
        want = clean_title(title)[0] if title else None
        obj = d.get("current_objective")
        objective = obj["text"] if isinstance(obj, dict) and isinstance(obj.get("text"), str) and obj["text"] else None
        done, total = _uint(d.get("objectives_completed")), _uint(d.get("objectives_total"))
        ends = _uint(d.get("ends_at_unix_ms"))             # int64: a JSON string
        ends = ends or None
        out.update(title=want, objective=objective, objectives_completed=done if total else None,
                   objectives_total=total or None, ends_at_unix_ms=ends)
        cid = d.get("contract_id") if isinstance(d.get("contract_id"), str) and d["contract_id"].strip() else None
        if want is None and cid is None:                   # details that name nothing: cannot match
            for a in active:
                a["tracked"] = None
            return out
        # contract_id = the log's mission_id is UNVERIFIED (no frame with details recorded yet); the title
        # match is what has worked so far
        row = next((a for a in active if cid and a["key"] == key_of(cid)), None) \
            or next((a for a in active if want and a["title"] == want), None)
        if row is None:
            if want is None:                               # an id we do not know and no title: nothing to show
                return out
            row = {"key": "tracked", "title": want, "type": None, "giver": d.get("giver_name") or None,
                   "contract": None, "accepted": None, "shared": False, "objective": None,
                   "objectives_done": None, "objectives_total": None, "blueprint": bool(_BP_TAG.search(title)),
                   "expires": None}
            active.insert(0, row)
        for a in active:
            a["tracked"] = a is row
        if objective:
            row["objective"] = objective
        if total:
            row["objectives_done"], row["objectives_total"] = done or 0, total
        if ends:
            row["expires"] = round(ends / 1000.0, 3)       # the game's own end time beats the game-data limit
        return out


LIGHTS = {"pwr": "power", "wpn": "weapons", "thr": "thrusters", "shld": "shields", "cool": "coolers",
          "qdrv": "quantum", "radr": "radar", "prox": "proximity", "hit": "hit", "misl": "missile"}


def light_state(raw) -> tuple[str, bool]:
    """Annunciator enum name -> (off | nominal | minor | major | unknown, flashing). Covers the _ON and
    _FLASHING forms of minor and major."""
    v = str(raw or "").removeprefix("ANNUNCIATOR_STATE_")
    level = "off" if v == "OFF" else "nominal" if v == "NOMINAL" else "minor" if v.startswith("MINOR") \
        else "major" if v.startswith("MAJOR") else "unknown"
    return level, v.endswith("FLASHING")


def _f(v, lo=None, hi=None) -> float | None:
    """A finite number within [lo, hi], else None (absent, bool, NaN, FLT_MAX sentinel)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e30:
        return None
    return float(v) if (lo is None or v >= lo) and (hi is None or v <= hi) else None


def _enum(raw, prefix: str) -> str | None:
    v = str(raw or "")
    v = v.removeprefix(prefix).lower() if v.startswith(prefix) else ""
    return v if v and v != "unspecified" else None


def seat_label(frame: dict | None, cls: str | None) -> str | None:
    """"Orig_m80_Seat_Pilot_123456789" in an ORIG_m80 -> "Pilot": ship prefix, entity id and "Seat" removed."""
    st = ((frame or {}).get("actor") or {}).get("state") if isinstance((frame or {}).get("actor"), dict) else None
    raw = st.get("seat_name") if isinstance(st, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    name = re.sub(r"_\d{6,}$", "", raw)
    if cls and name.lower().startswith(cls.lower()):
        name = name[len(cls):]
    words = [w for w in re.split(r"_+", name) if w and w.lower() != "seat"]
    return " ".join(words)[:40] or None


def actor_mode(frame: dict | None) -> str | None:
    """onfoot | eva | pilot | gunner | crew | seated, or None without a frame."""
    st = ((frame or {}).get("actor") or {}).get("state") if isinstance((frame or {}).get("actor"), dict) else None
    if not isinstance(st, dict):
        return None
    loco = _enum(st.get("locomotion"), "ACTOR_LOCOMOTION_STATE_")
    if loco == "seated":
        return _enum(st.get("crew_role"), "ACTOR_CREW_ROLE_") or "seated"
    return {"on_foot": "onfoot", "eva": "eva"}.get(loco or "")


def vitals_view(frame: dict | None) -> dict | None:
    """heart_rate (bpm), health and oxygen 0..1, body temperature in deg C; None values when unset."""
    vt = ((frame or {}).get("actor") or {}).get("vitals") if isinstance((frame or {}).get("actor"), dict) else None
    if not isinstance(vt, dict):
        return None

    def gauge(g):
        cur, mx = (_f(g.get("current")), _f(g.get("max"))) if isinstance(g, dict) else (None, None)
        return round(max(0.0, min(1.0, cur / mx)), 3) if cur is not None and mx else None

    bt = vt.get("body_temperature")
    temp = _f(bt.get("current")) if isinstance(bt, dict) else None
    hr = _f(vt.get("heart_rate"), 0)
    return {"heart_rate": round(hr) if hr else None, "health": gauge(vt.get("health")),
            "oxygen": gauge(vt.get("oxygen")), "temperature": round(temp, 1) if temp else None,
            "hunger": gauge(vt.get("hunger")), "thirst": gauge(vt.get("thirst"))}  # 1 = full, None = not sent


def ship_view(frame: dict | None, caps=None) -> dict | None:
    """The `ship` block of /api/missions: the vehicle you are in, from a live frame. None on foot or
    without a stream. A value the stream does not carry is None, never 0.

    `lights`: cockpit warning lights (off / nominal / minor / major; `flashing` names the ones that blink).
    `hull`, `shield`, `shield_faces`, `master`, `spooled`: only on builds whose stream has them (5.0).
    `defence`: static game data for the stock ship, never live. `caps`: a shipcaps.ShipCaps or None."""
    vs = (frame or {}).get("vehicle")
    vs = vs.get("state") if isinstance(vs, dict) else None
    if not isinstance(vs, dict) or not (vs.get("class_name") or vs.get("name")):
        return None

    def d(o, k):
        return o.get(k) if isinstance(o, dict) and isinstance(o.get(k), dict) else {}

    def r3(v):
        return round(v, 3) if v is not None else None

    cls = vs.get("class_name") or None
    ann = d(vs, "annunciators")
    states = {name: light_state(ann.get(k)) for k, name in LIGHTS.items() if k in ann}
    lights = {name: st[0] for name, st in states.items()}
    sh, fl = d(vs, "shields"), d(vs, "flight")
    fs, ins, pw, mm = d(fl, "state"), d(fl, "instruments"), d(vs, "power"), d(vs, "master_mode")
    info = caps.info(cls) if caps is not None else None
    worst = "major" if "major" in lights.values() else "minor" if "minor" in lights.values() else "ok"
    role = actor_mode(frame)
    role = role if role in ("pilot", "gunner", "crew") else None
    hyd, qt = _f(ins.get("hydrogen_fuel"), 0, 1), _f(ins.get("quantum_fuel"), 0, 1)
    blind = role != "pilot" and not hyd and not qt        # other seats read 0 for the pilot's instruments:
    if blind:                                              # not reported, not empty / standing still
        hyd = qt = None
    faces = sh.get("faces") if isinstance(sh.get("faces"), list) else None
    faces = [r3(_f(x, 0, 1)) for x in faces[:8]] if faces else None
    speed, head = _f(ins.get("speed"), 0), _f(ins.get("heading"))
    if blind and not speed and not head:
        speed = head = None
    g = d(ins, "g_meter")
    boost = d(ins, "boost")
    cm = {}
    for c in (d(frame or {}, "weapons").get("countermeasures") or []):
        name = _enum(c.get("type"), "COUNTERMEASURE_TYPE_") if isinstance(c, dict) else None
        if name and isinstance(c.get("amount"), int):
            cm[name] = c["amount"]
    gear = _enum(fs.get("gear"), "VEHICLE_COMPONENT_DEPLOYMENT_STATE_")
    vtype = _enum(vs.get("type"), "VEHICLE_TYPE_")
    return {"class": cls, "name": (info or {}).get("display_name") or gamelog.display_class(cls) or cls,
            "role": role, "vehicle_type": {"spaceship": "ship"}.get(vtype or "", vtype),
            "landed": fs.get("is_landed") if isinstance(fs.get("is_landed"), bool) else None, "gear": gear,
            "master": {"navigation": "nav"}.get(m := _enum(mm.get("mode"), "VEHICLE_MASTER_MODE_") or "", m) or None,
            "spooled": mm.get("spooled") if isinstance(mm.get("spooled"), bool) and mm.get("mode") else None,
            "speed": round(speed) if speed is not None else None,
            "heading": int(head) % 360 if head is not None else None,
            "altitude": (lambda a: round(a) if a is not None else None)(
                _f(ins.get("altitude")) if _f(ins.get("altitude")) is not None else _f(ins.get("radar_altitude"))),
            "g": r3(_f(g.get("current"))), "g_peak": r3(_f(g.get("max"))),
            # G-safe (the flight computer's G limiter): None when the stream does not say
            "g_safe": (lambda v: v if isinstance(v, bool) else None)(d(d(fl, "settings"), "ifcs_g_safe").get("active")),
            "hydrogen": r3(hyd), "quantum": r3(qt), "boost": r3(_f(boost.get("reserves"), 0, 1)),
            "lights": lights, "flashing": [n for n, st in states.items() if st[1]], "warning": worst,
            "hull": r3(_f(vs.get("health"), 0, 1)), "shield": r3(_f(sh.get("level"), 0, 1)),
            "shield_faces": faces,
            "shields_on": bool(pw.get("shield_generators") and pw.get("shield_emitters"))
            if "shield_generators" in pw else None,
            "power_off": sorted(k for k, v in pw.items() if v is False),
            "cm": cm or None,
            "defence": caps.defence(cls) if caps is not None else None}


def flight_view(frame: dict | None, caps=None) -> dict:
    """The light answer for fast polling: only what changes every second."""
    return {"now": round(time.time(), 3), "mode": actor_mode(frame), "ship": ship_view(frame, caps),
            "vitals": vitals_view(frame)}


def balance_of(frame: dict | None) -> int | None:
    """`actor.state.uec_balance` (int64 -> JSON string) as an int, or None."""
    try:
        return int(frame["actor"]["state"]["uec_balance"])
    except (KeyError, TypeError, ValueError):
        return None


def unavailable(reason: str) -> dict:
    return {"available": False, "reason": reason, "now": round(time.time(), 3)}


def mock_state() -> MissionsState:
    """Synthetic state for --mock: one active contract, one cooling down, a short history."""
    st = MissionsState(cooldowns={"Mock_Bounty_Stanton_Easy": {"cooldown_min": 10.0, "latest_min": 15.0}})
    now = time.time()
    iso = lambda ago: dt.datetime.fromtimestamp(now - ago, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    mid = lambda n: f"{n:08d}-0000-4000-8000-000000000000"  # noqa: E731
    st.on_session_event({"kind": "join", "ts": iso(5400), "shard": "pub_euw1b_0000001_010"})
    lines = []
    for n, (acc, end) in enumerate(((3000, 2700), (1500, 1260), (500, 240)), start=1):
        lines += [f'<{iso(acc)}> <SHUDEvent_OnNotification> Added notification "Contract Accepted:  Mock Bounty: " '
                  f"[1] to queue. New queue size: 1, MissionId: [{mid(n)}], ObjectiveId: []",
                  f"<{iso(acc)}> <CLocalMissionPhaseMarker::CreateMarker> Creating objective marker: missionId "
                  f"[{mid(n)}], generator name [Mock_Generator], contract [Mock_Bounty_Stanton_Easy_0],",
                  f"<{iso(end)}> <EndMission> Ending mission for player. MissionId[{mid(n)}] Player[TestPilot_1] "
                  "PlayerId[1] CompletionType[Complete] Reason[Mission Ended]"]
    lines += [f'<{iso(120)}> <SHUDEvent_OnNotification> Added notification "Contract Accepted:  Mock Delivery: " '
              f"[1] to queue. New queue size: 1, MissionId: [{mid(9)}], ObjectiveId: []",
              f'<{iso(110)}> <SHUDEvent_OnNotification> Added notification "New Objective: Collect the package: " '
              f"[2] to queue. New queue size: 1, MissionId: [{mid(9)}], ObjectiveId: [{mid(90)}]",
              f'<{iso(230)}> <SHUDEvent_OnNotification> Added notification "Received Blueprint: Mock Rifle: " '
              "[3] to queue. New queue size: 1, MissionId: [], ObjectiveId: []"]
    for line in lines:
        st.feed(line)
    for run in list(st.store.runs.values()):
        st.store.add_run({**run, "auec": 25000})
    return st


# ---- history import / CLI ------------------------------------------------------------------------------

def import_history(channel_dir: pathlib.Path, store: Store, cooldowns: dict | None = None) -> dict:
    """Fold `logbackups/*.log` (oldest first) and `Game.log` into `store`. Idempotent."""
    files = sorted((channel_dir / "logbackups").glob("*.log"), key=lambda p: p.stat().st_mtime)
    if (channel_dir / "Game.log").is_file():
        files.append(channel_dir / "Game.log")
    before = (len(store.runs), sum(len(v) for v in store.shards.values()), len(store.blueprints))
    for p in files:
        st = MissionsState(store, cooldowns)
        try:
            with p.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    ev = gamelog.parse_line(line)
                    if ev:
                        st.on_session_event(ev)
                    else:
                        st.feed(line)
        except OSError:
            continue
        st._close_records(st._last_t(), "log_end") if p.name != "Game.log" else st.finish()
    if store.db:
        store.db.maybe_commit(force=True)
    after = (len(store.runs), sum(len(v) for v in store.shards.values()), len(store.blueprints))
    return {"files": len(files), "runs": after[0], "new_runs": after[0] - before[0], "shards": len(store.shards),
            "new_visits": after[1] - before[1], "blueprints": after[2], "new_blueprints": after[2] - before[2]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=("import", "status", "stats"))
    ap.add_argument("--channel", default="LIVE", type=str.upper, choices=gamelog.CHANNELS)
    ap.add_argument("--sc-dir", default=os.environ.get("SC_DIR") or None)
    args = ap.parse_args(argv)
    base = pathlib.Path(args.sc_dir) if args.sc_dir else paths.find_sc_dir()
    if base is None:
        sys.exit(f"no Star Citizen install found ({paths.describe_search()}); pass --sc-dir")
    from . import gamedata_hub
    store = Store(STATE_DIR / args.channel.lower())
    cds = load_cooldowns(args.channel, build=gamedata_hub.installed_build(base, args.channel))
    rep = import_history(base / args.channel, store, cds)
    if args.cmd == "import":
        print(json.dumps(rep))
        return
    if args.cmd == "stats":
        print(json.dumps(store.db.stats() if store.db else {}, indent=1))
        return
    st = MissionsState(store, cds)
    with contextlib.suppress(OSError), (base / args.channel / "Game.log").open(encoding="utf-8", errors="replace") as f:
        for line in f:
            ev = gamelog.parse_line(line)
            st.on_session_event(ev) if ev else st.feed(line)
    print(json.dumps(st.public(), indent=1))


if __name__ == "__main__":
    main()
