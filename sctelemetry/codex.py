"""Opt-in StarOrg Codex lookup: which blueprints a contract can reward, and which of them you own.

Off by default (`--codex` / `$SCTELEMETRY_CODEX=1`). Runs the user's own `starorg-codex` command-line tool,
read-only and local (no network, nothing written outside `.tmp/codex/`):

- `starorg-codex gamedata --channel CH --out .tmp/codex/<channel>/gamedata.json`, once per installed build;
- `starorg-codex --json blueprints list --channel CH`, the owned blueprints of the channel's active character,
  refreshed every few minutes.

Join: contract `debugName` (Game.log's `contract [X]` without `_<n>`) -> `blueprintRewards[].pool` ->
`blueprintPools[].blueprints[]` -> `blueprints[]` record -> `id`; owned = that id is in the owned list.
Blueprints the store only knows by name (the ones read from Game.log carry no ids) are matched by display
name: the export gives each blueprint's name key, and the installed game's own `global.ini` (read-only) gives
the text. The blueprint toasts this bridge has seen count the same way, so one earned a minute ago is owned
at once. Without a readable `global.ini` those count as missing, and a missing blueprint is shown by its
item class instead of its name.

Mission details come from the same export (schema 9+, documented in starorg-codex
crates/starorg-core/src/model/missions.rs): personal cooldown and board respawn in minutes, the CrimeStat
range that may take the contract, the minimum standing, reputation paid on success, once-only, systems.
They are added to mission rows as `details`. Every field is optional in the export and is left out here
when the export has none. No display text is exported, only localisation keys, so names are record names.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

from . import gamedata_hub, stubs

CACHE_DIR = stubs.ROOT / ".tmp" / "codex"
OWNED_REFRESH_S = 300.0
TIMEOUT_S = 120.0
MISSING_NAMES = 6
DETAILS_SCHEMA = 9          # gamedata.json `schema` that carries cooldown / respawn (8: crimeStat)
REPUTATION_ROWS = 3


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _minutes(o) -> dict | None:
    """{"minutes", "variation"?} of the export -> {"min": m - variation, "max": m + variation} (the game
    rolls the time within plus or minus the variation, same reading as missions.gamedata_cooldowns). None when unset.

    The export copies the game's raw minutes; how the game applies the variation is not documented anywhere.
    Plus-or-minus is this project's inference from play: a contract with cooldown 5 +/- 5 and respawn 5 +/- 2 came
    back after 6 minutes, which a one-sided "never earlier than the base time" reading (10) cannot produce, and
    none came back later than the upper bound. So "max" is the firm bound and "min" an estimate."""
    m = _num(o.get("minutes")) if isinstance(o, dict) else None
    if m is None or m < 0:
        return None
    var = max(_num(o.get("variation")) or 0.0, 0.0)
    return {"min": round(max(0.0, m - var), 2), "max": round(m + var, 2)}


def contract_details(c: dict, standings: dict[str, dict]) -> dict:
    """The parts of one export contract a player plans around. Empty dict when it has none."""
    out: dict = {}
    for key, src in (("cooldown_min", "cooldown"), ("respawn_min", "respawn")):
        v = _minutes(c.get(src))
        if v:
            out[key] = v
    cs = c.get("crimeStat")
    if isinstance(cs, dict) and (_num(cs.get("min")) is not None or _num(cs.get("max")) is not None):
        out["crime_stat"] = {"min": _num(cs.get("min")), "max": _num(cs.get("max"))}
    ms = c.get("minStanding")
    if isinstance(ms, str) and ms:
        st = standings.get(ms.lower()) or {}
        out["min_standing"] = {"name": ms, "min_reputation": _num(st.get("minReputation"))}
    rep = [{"faction": short(str(r.get("faction", ""))), "amount": _num(r.get("amount"))}
           for r in c.get("reputation") or []
           if isinstance(r, dict) and r.get("onSuccess") and _num(r.get("amount"))]
    if rep:
        out["reputation"] = sorted(rep, key=lambda r: -abs(r["amount"]))[:REPUTATION_ROWS]
    if c.get("onceOnly") is True:
        out["once_only"] = True
    systems = [s for s in c.get("systems") or [] if isinstance(s, str) and s]
    if systems:
        out["systems"] = systems
    if isinstance(c.get("itemRewards"), list) and c["itemRewards"]:
        out["item_rewards"] = len(c["itemRewards"])
    return out


def find_binary(explicit: str | None = None) -> str | None:
    return explicit or shutil.which("starorg-codex")


def short(record: str | None) -> str:
    return (record or "").rsplit(".", 1)[-1].lower()


def pretty(cls: str | None) -> str:
    return (cls or "?").replace("_", " ").strip()


def norm_name(name: str | None) -> str:
    """A blueprint's display name for comparing: no `[H]` / `[E-S3]` tags in front, plain spaces, lower case."""
    n = (name or "").replace("\u00a0", " ").strip()
    while n.startswith("[") and "]" in n:
        n = n[n.index("]") + 1:].lstrip()
    return " ".join(n.split()).lower()


def loc_key(key: str | None) -> str:
    """`@item_NameX` of the export -> `item_namex`, the key as `global.ini` has it (compared in lower case)."""
    return (key or "").lstrip("@").strip().lower()


def find_global_ini(sc_dir, channel: str) -> pathlib.Path | None:
    """The installed channel's English text file, whatever case the folders have (Wine keeps the game's)."""
    if not sc_dir:
        return None
    here = pathlib.Path(sc_dir) / str(channel).upper()
    for part in ("data", "localization", "english", "global.ini"):
        try:
            here = next((c for c in here.iterdir() if c.name.lower() == part), None)
        except OSError:
            return None
        if here is None:
            return None
    return here


def read_names(path: pathlib.Path, wanted: set[str]) -> dict[str, str]:
    """{key (lower): text} for the wanted keys of a `global.ini` (`key=text`, or `key,P=text`)."""
    out: dict[str, str] = {}
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            key, sep, text = line.partition("=")
            if not sep:
                continue
            key = key.split(",", 1)[0].strip().lower()
            if key in wanted and text.strip():
                out[key] = text.strip()
    return out


class Codex:
    def __init__(self, channel: str, sc_dir=None, binary: str | None = None, run=subprocess.run):
        self.channel, self.sc_dir, self.binary, self._run = str(channel).upper(), sc_dir, binary, run
        self.contracts: dict[str, list[dict]] = {}   # contract debugName (lower) -> [{id, name, chance}]
        self.details: dict[str, dict] = {}           # contract debugName (lower) -> contract_details()
        self.names: dict[str, str] = {}              # lower -> debugName as the export spells it
        self.on_gamedata = None                      # called with self after each export load (server hook)
        self.schema = 0                              # gamedata.json schema of the loaded export
        self.owned: dict[str, str] = {}              # blueprint id -> display name
        self.owned_names: set[str] = set()           # norm_name of owned entries the store has no id for
        self.display: dict[str, str] = {}            # blueprint id -> display name from global.ini
        self.names_source = None                     # () -> more owned display names (the bridge's toasts)
        self._keys: dict[str, str] = {}              # blueprint id -> loc_key of what it produces
        self.build: str | None = None
        self.error: str | None = None
        self.loaded = False
        self.version = 0

    # -- loading (blocking; call through asyncio.to_thread) --

    def _exec(self, *args) -> bytes:
        r = self._run([self.binary, *args], capture_output=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"starorg-codex {args[0] if args[0] != '--json' else args[1]} exited {r.returncode}")
        return r.stdout

    def load_gamedata(self) -> None:
        build = gamedata_hub.installed_build(self.sc_dir, self.channel) or "unknown"
        out = CACHE_DIR / self.channel.lower() / "gamedata.json"
        mark = out.with_suffix(".build")
        if not (out.is_file() and mark.is_file() and mark.read_text(encoding="utf-8").strip() == build
                and build != "unknown"):
            out.parent.mkdir(parents=True, exist_ok=True)
            self._exec("gamedata", "--channel", self.channel, "--out", str(out))
            mark.write_text(build, encoding="utf-8")
        self.index(json.loads(out.read_text(encoding="utf-8")))
        self.build = build
        self.load_names()

    def load_names(self) -> None:
        """Display names of the reward blueprints, from the installed game's `global.ini`. Optional: without
        the file, blueprints known by name only stay unmatched, as before."""
        try:
            ini = find_global_ini(self.sc_dir, self.channel)
            names = read_names(ini, set(self._keys.values())) if ini else {}
        except OSError:
            names = {}
        self.display = {i: names[k] for i, k in self._keys.items() if k in names}
        self.version += 1

    def index(self, gd: dict) -> None:
        bps = {short(b.get("recordName")): b for b in gd.get("blueprints") or [] if isinstance(b, dict)}
        pools = {str(p.get("name", "")).lower(): p.get("blueprints") or []
                 for p in gd.get("blueprintPools") or [] if isinstance(p, dict)}
        self.schema = gd.get("schema") if isinstance(gd.get("schema"), int) else 0
        standings = {str(s.get("name", "")).lower(): s for s in gd.get("reputationStandings") or [] if isinstance(s, dict)}
        details: dict[str, dict] = {}
        contracts: dict[str, dict[str, dict]] = {}
        keys: dict[str, str] = {}
        for c in gd.get("contracts") or []:
            if not isinstance(c, dict) or not c.get("debugName"):
                continue
            if self.schema >= DETAILS_SCHEMA:
                d = contract_details(c, standings)
                if d:  # one debugName can sit in two generators: the first value of each field wins
                    self.names.setdefault(c["debugName"].lower(), c["debugName"])
                    have = details.setdefault(c["debugName"].lower(), {})
                    for k, v in d.items():
                        have.setdefault(k, v)
            if not c.get("blueprintRewards"):
                continue
            rows = contracts.setdefault(c["debugName"].lower(), {})   # one debugName can sit in two generators
            for rw in c["blueprintRewards"]:
                for e in pools.get(str(rw.get("pool", "")).lower(), []):
                    b = bps.get(str(e.get("blueprint", "")).lower())
                    if b and b.get("id") and b["id"] not in rows:
                        rows[b["id"]] = {"id": b["id"], "name": pretty(b.get("produces")), "chance": rw.get("chance")}
                        if loc_key(b.get("producesNameKey")):
                            keys[b["id"]] = loc_key(b.get("producesNameKey"))
        self._keys = keys
        self.contracts = {k: list(v.values()) for k, v in contracts.items()}
        self.details = details
        self.loaded = True
        self.version += 1

    def load_owned(self) -> None:
        d = json.loads(self._exec("--json", "blueprints", "list", "--channel", self.channel))
        owned, by_name = {}, set()
        for e in d.get("entries") or []:
            ent = e.get("entry") if isinstance(e, dict) else None
            ids = (ent or {}).get("ids") or []
            for i in ids:
                owned[i] = ent.get("name") or ""
            if ent and not ids and norm_name(ent.get("name")):
                by_name.add(norm_name(ent.get("name")))
        if owned != self.owned or by_name != self.owned_names:
            self.owned, self.owned_names = owned, by_name
            self.version += 1

    def _owns(self, row: dict, names: set[str]) -> bool:
        return row["id"] in self.owned or norm_name(self.display.get(row["id"])) in names

    # -- lookups --

    def rewards(self, contract: str | None) -> dict | None:
        """{"total", "owned", "missing": [names]} for a contract that can reward blueprints, else None."""
        rows = self.contracts.get((contract or "").lower())
        if not rows:
            return None
        names = set(self.owned_names)
        if self.names_source is not None:
            with contextlib.suppress(Exception):   # optional side data: never breaks the lookup
                names |= {norm_name(n) for n in self.names_source()}
        names.discard("")
        missing = [self.display.get(r["id"]) or r["name"] for r in rows if not self._owns(r, names)]
        return {"total": len(rows), "owned": len(rows) - len(missing), "missing": missing[:MISSING_NAMES]}

    def details_for(self, contract: str | None) -> dict | None:
        """Planning details of a contract (see contract_details), or None when the export has none."""
        d = self.details.get((contract or "").lower())
        return json.loads(json.dumps(d)) if d else None  # a deep copy: callers may edit their row

    def cooldown_entries(self) -> dict[str, dict]:
        """{debugName: {"basis": "codex", "cooldown_min", "latest_min", "once_only"}} in the shape of
        missions.load_cooldowns: earliest = shortest personal cooldown + shortest respawn, latest = both longest.
        Only contracts with a cooldown, a respawn or once-only."""
        out = {}
        for k, d in self.details.items():
            pc, rt = d.get("cooldown_min") or {}, d.get("respawn_min") or {}
            latest = (pc.get("max") or 0.0) + (rt.get("max") or 0.0)
            if latest > 0 or d.get("once_only"):
                out[self.names.get(k, k)] = {"basis": "codex", "cooldown_min": (pc.get("min") or 0.0) + (rt.get("min") or 0.0),
                                             "latest_min": latest, "once_only": bool(d.get("once_only"))}
        return out

    def owns_name(self, name: str | None) -> bool:
        n = (name or "").strip().lower()
        return bool(n) and any(v.strip().lower() == n for v in self.owned.values())

    def status(self) -> dict:
        return {"available": self.loaded, "build": self.build, "owned_total": len(self.owned),
                "contracts_with_blueprints": len(self.contracts), "contracts_with_details": len(self.details),
                "schema": self.schema, "error": self.error}

    def annotate(self, payload: dict) -> dict:
        """Add `rewards` and `details` to active / cooldown rows and fill `blueprints.codex` of a /api/missions payload."""
        if payload.get("available") and self.loaded:
            for row in (payload.get("active") or []) + (payload.get("cooldowns") or []):
                det = self.details_for(row.get("contract"))
                if det:
                    row["details"] = det
                rw = self.rewards(row.get("contract"))
                if rw:
                    row["rewards"] = rw
                    row["blueprint"] = True
        if isinstance(payload.get("blueprints"), dict):
            payload["blueprints"]["codex"] = self.status()
        return payload

    async def run(self):
        """Background task: export once, then keep the owned list fresh. Failures only set `error`."""
        last_gd = False
        while True:
            try:
                if not last_gd:
                    await asyncio.to_thread(self.load_gamedata)
                    last_gd = True
                    if self.on_gamedata:
                        self.on_gamedata(self)
                await asyncio.to_thread(self.load_owned)
                self.error = None
            except Exception as e:  # noqa: BLE001 - optional side data, never stops the bridge
                msg = f"{type(e).__name__}: {e}"[:120]
                if msg != self.error:
                    print(f"[codex] {msg}", file=sys.stderr, flush=True)
                self.error = msg
            await asyncio.sleep(OWNED_REFRESH_S)


def enabled_by_env() -> bool:
    from . import envcompat
    return envcompat.getenv("CODEX") == "1"


if __name__ == "__main__":
    c = Codex(sys.argv[1] if len(sys.argv) > 1 else "LIVE", sc_dir=os.environ.get("SC_DIR"), binary=find_binary())
    t = time.time()
    c.load_gamedata()
    c.load_owned()
    print(json.dumps({**c.status(), "took_s": round(time.time() - t, 1)}))
