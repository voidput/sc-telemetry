"""Local analytics store for the missions module: one SQLite file per channel.

Holds what the JSONL history cannot answer: how long each server connection and shard stay lasted, how
they ended, disconnects, inventory request results per minute, time per ship, plus a mirror of the
finished runs so everything can be joined. Fed by `missions.MissionsState` (live and `import`), so a
replay of a Game.log from its start writes the same rows again (idempotent upserts).

Privacy: same rules as the rest of the module. No player name or id, no server address, no coordinates,
no mission uuid. The wallet balance is never stored, only income / spent sums of a session.
"""
from __future__ import annotations

import contextlib
import pathlib
import sqlite3
import statistics
import sys
import threading
import time

from . import gamelog

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (      -- one server connection (or the menu time before the first)
  start REAL PRIMARY KEY, game_start REAL, kind TEXT, "end" REAL, left REAL, end_reason TEXT,
  income INTEGER, spent INTEGER, accepted INTEGER, complete INTEGER, fail INTEGER, abandon INTEGER,
  disconnects INTEGER, deaths INTEGER, ships_lost INTEGER, blueprints INTEGER, open INTEGER);
CREATE TABLE IF NOT EXISTS stays (         -- one uninterrupted stay on one shard
  start REAL PRIMARY KEY, session REAL, shard TEXT, region TEXT, kind TEXT, "end" REAL, end_reason TEXT,
  open INTEGER);
CREATE TABLE IF NOT EXISTS disconnects (t REAL PRIMARY KEY, cause TEXT, reason TEXT, shard TEXT);
CREATE TABLE IF NOT EXISTS inv_minutes (minute INTEGER, shard TEXT, ok INTEGER, fail INTEGER,
  PRIMARY KEY (minute, shard));
CREATE TABLE IF NOT EXISTS ship_time (day TEXT, class TEXT, role TEXT, seconds REAL,
  PRIMARY KEY (day, class, role));
CREATE TABLE IF NOT EXISTS runs (
  key TEXT PRIMARY KEY, contract TEXT, title TEXT, type TEXT, accepted REAL, ended REAL, dur_s REAL,
  result TEXT, shard TEXT, shared INTEGER, auec INTEGER);
CREATE TABLE IF NOT EXISTS blueprints (name TEXT, t REAL, contract TEXT, PRIMARY KEY (name, t));
CREATE INDEX IF NOT EXISTS stays_shard ON stays (shard);
CREATE INDEX IF NOT EXISTS runs_ended ON runs (ended);
"""
MIGRATIONS = ("ALTER TABLE stays ADD COLUMN node TEXT", "ALTER TABLE stays ADD COLUMN build TEXT",
              "ALTER TABLE inv_minutes ADD COLUMN place TEXT", "ALTER TABLE disconnects ADD COLUMN place TEXT",
              "CREATE TABLE IF NOT EXISTS seat_time (day TEXT, class TEXT, role TEXT, seat TEXT, seconds REAL, "
              "PRIMARY KEY (day, class, role, seat))",
              "CREATE TABLE IF NOT EXISTS ship_uses (t REAL PRIMARY KEY, class TEXT)",   # left the pilot seat
              "INSERT INTO seat_time SELECT day, class, role, '', seconds FROM ship_time "
              "WHERE NOT EXISTS (SELECT 1 FROM seat_time)",
              "DELETE FROM ship_time",
              'CREATE TABLE IF NOT EXISTS places (start REAL PRIMARY KEY, shard TEXT, place TEXT, "end" REAL)')
COMMIT_EVERY_S = 2.0


def shard_build(shard: str | None) -> str | None:
    """"pub_use1b_13165946_460" -> "13165946" (the changelist the shard runs)."""
    return next((p for p in (shard or "").split("_") if p.isdigit() and len(p) >= 7), None)
_SESSION_COLS = ("game_start", "kind", "end", "left", "end_reason", "income", "spent", "accepted", "complete",
                 "fail", "abandon", "disconnects", "deaths", "ships_lost", "blueprints", "open")


class StatsDB:
    def __init__(self, path: pathlib.Path | str):
        self.path = str(path)
        self.lock = threading.RLock()
        self._last_commit = 0.0
        self._dirty = False
        if self.path != ":memory:":
            pathlib.Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # autocommit + WAL: every write is its own short transaction, so a second process (the import
        # CLI next to a running bridge) never waits on an open one
        self.con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=2.0)
        self.con.row_factory = sqlite3.Row
        with self.lock:
            with contextlib.suppress(sqlite3.Error):
                self.con.execute("PRAGMA journal_mode=WAL")
                self.con.execute("PRAGMA synchronous=NORMAL")
            self.con.executescript(SCHEMA)
            for sql in MIGRATIONS:
                with contextlib.suppress(sqlite3.Error):   # "duplicate column": already migrated
                    self.con.execute(sql)

    # -- writes (never raise: analytics must not break the live page) --

    def _x(self, sql: str, args=()) -> None:
        with self.lock:
            try:
                self.con.execute(sql, args)
            except sqlite3.Error as e:
                print(f"[stats] write failed: {type(e).__name__}", file=sys.stderr, flush=True)

    def maybe_commit(self, force: bool = False) -> None:
        """Kept for callers: writes are autocommitted."""
        self._dirty = False

    def close(self) -> None:
        self.maybe_commit(force=True)
        with self.lock, contextlib.suppress(sqlite3.Error):
            self.con.close()

    def session(self, start: float | None, **f) -> None:
        """Upsert. Wallet sums only grow: a log replay (which has no wallet) never lowers stored sums."""
        if start is None:
            return
        vals = [f.get(c) for c in _SESSION_COLS]
        cols = ", ".join(f'"{c}"' for c in _SESSION_COLS)
        sets = ", ".join(
            f'"{c}" = MAX(COALESCE("{c}", 0), COALESCE(excluded."{c}", 0))' if c in ("income", "spent")
            else f'"{c}" = excluded."{c}"' for c in _SESSION_COLS)
        self._x(f"INSERT INTO sessions (start, {cols}) VALUES (?{', ?' * len(vals)}) "
                f"ON CONFLICT(start) DO UPDATE SET {sets}", [start, *vals])
        if f.get("open"):
            self._x("UPDATE sessions SET open = 0 WHERE open = 1 AND start < ?", (start,))

    def stay(self, start: float | None, session, shard, kind, end, end_reason, open_: bool, node=None) -> None:
        """`node`: fingerprint of the shard instance (a hash, see missions); a new one = shard replaced."""
        if start is None or not shard:
            return
        self._x('INSERT INTO stays (start, session, shard, region, kind, "end", end_reason, open, node, build) '
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(start) DO UPDATE SET "
                '"end" = excluded."end", end_reason = excluded.end_reason, open = excluded.open, '
                "node = COALESCE(excluded.node, node)",
                (start, session, shard, gamelog.parse_shard(shard).get("region_name"), kind, end, end_reason,
                 int(open_), node, shard_build(shard)))
        if open_:
            self._x("UPDATE stays SET open = 0 WHERE open = 1 AND start < ?", (start,))

    def disconnect(self, t, cause, reason, shard, place=None) -> None:
        if t is not None:
            self._x("INSERT OR REPLACE INTO disconnects (t, cause, reason, shard, place) VALUES (?, ?, ?, ?, ?)",
                    (t, str(cause), (reason or "")[:80], shard, place))

    def inv_minute(self, minute: int, shard: str | None, ok: int, fail: int, place=None) -> None:
        self._x("INSERT OR REPLACE INTO inv_minutes (minute, shard, ok, fail, place) VALUES (?, ?, ?, ?, ?)",
                (minute, shard or "", ok, fail, place))

    def place(self, start, shard, place, end) -> None:
        if start is not None and place:
            self._x('INSERT INTO places (start, shard, place, "end") VALUES (?, ?, ?, ?) '
                    'ON CONFLICT(start) DO UPDATE SET "end" = excluded."end"', (start, shard, place, end))

    def instance(self, shard: str, node: str, start: float) -> dict:
        """What is known about this instance of a shard when you connect to it at `start`."""
        prev = self._q("SELECT node, start, \"end\" FROM stays WHERE shard = ? AND start < ? AND node IS NOT NULL "
                       "ORDER BY start DESC LIMIT 1", (shard, start))
        same = self._q("SELECT MIN(start) first, COUNT(*) n FROM stays WHERE shard = ? AND node = ? AND start < ?",
                       (shard, node, start))[0]
        return {"replaced": (prev[0]["node"] != node) if prev else None,
                "last_seen_before": (prev[0]["end"] or prev[0]["start"]) if prev else None,
                "first_seen": same["first"] if same["first"] is not None else start, "visits": same["n"] + 1}

    def ship_seconds(self, day: str, cls: str, role: str | None, seat: str | None, seconds: float) -> None:
        self._x("INSERT INTO seat_time (day, class, role, seat, seconds) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(day, class, role, seat) DO UPDATE SET seconds = seconds + excluded.seconds",
                (day, cls, role or "", seat or "", seconds))

    def ship_use(self, t: float | None, cls: str | None) -> None:
        if t is not None and cls:
            self._x("INSERT OR IGNORE INTO ship_uses (t, class) VALUES (?, ?)", (t, cls))

    def run(self, r: dict) -> None:
        self._x("INSERT OR REPLACE INTO runs (key, contract, title, type, accepted, ended, dur_s, result, shard, "
                "shared, auec) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (r.get("key"), r.get("contract"), r.get("title"), r.get("type"), r.get("accepted"), r.get("ended"),
                 r.get("dur_s"), r.get("result"), r.get("shard"), int(bool(r.get("shared"))), r.get("auec")))

    def blueprint(self, rec: dict) -> None:
        if isinstance(rec.get("name"), str) and rec.get("t") is not None:
            self._x("INSERT OR IGNORE INTO blueprints (name, t, contract) VALUES (?, ?, ?)",
                    (rec["name"], rec["t"], rec.get("contract")))

    # -- reads --

    def _q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self.lock:
            try:
                return self.con.execute(sql, args).fetchall()
            except sqlite3.Error:
                return []

    def stats(self, now: float | None = None, days: int = 14) -> dict:
        """Everything the stats page shows. Durations in seconds, times in epoch seconds."""
        now = time.time() if now is None else now
        dur = 'MAX(0, COALESCE("end", start) - start)'
        tot = self._q(f"SELECT COUNT(*) n, COALESCE(SUM({dur}), 0) s, COUNT(DISTINCT shard) shards, MIN(start) first "
                      "FROM stays WHERE kind = 'pu'")[0]
        arena = self._q('SELECT COUNT(*) n, COALESCE(SUM(MAX(0, COALESCE(left, "end", start) - start)), 0) s '
                        "FROM sessions WHERE kind = 'arena'")[0]
        game = self._q('SELECT COALESCE(SUM(s), 0) s, COUNT(*) n FROM (SELECT MAX("end") - game_start s '
                       "FROM sessions WHERE game_start IS NOT NULL GROUP BY game_start)")[0]
        ses = [r["s"] for r in self._q(
            'SELECT MAX(0, COALESCE(left, "end", start) - start) s FROM sessions WHERE kind = \'pu\'') if r["s"] > 60]
        ends = self._q("SELECT COALESCE(end_reason, 'unknown') reason, COUNT(*) n FROM sessions WHERE kind = 'pu' "
                       "AND open = 0 GROUP BY 1 ORDER BY n DESC")
        dcs = self._q("SELECT COUNT(*) n FROM disconnects")[0]["n"]

        inv = {r["region"]: (r["ok"], r["fail"]) for r in self._q(
            "SELECT s.region region, SUM(i.ok) ok, SUM(i.fail) fail FROM inv_minutes i JOIN "
            "(SELECT DISTINCT shard, region FROM stays) s ON s.shard = i.shard GROUP BY s.region")}
        dc_reg = {r["region"]: r["n"] for r in self._q(
            "SELECT s.region region, COUNT(*) n FROM disconnects d JOIN (SELECT DISTINCT shard, region FROM stays) s "
            "ON s.shard = d.shard GROUP BY s.region")}
        regions = []
        for r in self._q(f"SELECT region, COUNT(*) stays, COUNT(DISTINCT shard) shards, SUM({dur}) s FROM stays "
                         "WHERE kind = 'pu' GROUP BY region ORDER BY s DESC"):
            ok, fail = inv.get(r["region"], (0, 0))
            n = dc_reg.get(r["region"], 0)
            regions.append({"region": r["region"], "time_s": round(r["s"]), "stays": r["stays"], "shards": r["shards"],
                            "disconnects": n, "drops_per_10h": round(n / (r["s"] / 36000), 2) if r["s"] > 3600 else None,
                            "inventory_fail_pct": round(100 * fail / (ok + fail), 1) if ok + fail >= 50 else None})

        def shard_rows(order: str, having: str = "") -> list[dict]:
            out = []
            for r in self._q(
                    f"SELECT st.shard shard, st.region region, COUNT(*) visits, SUM({dur}) s, MAX(st.start) last, "
                    "(SELECT COUNT(*) FROM disconnects d WHERE d.shard = st.shard) dcs, "
                    "(SELECT SUM(ok) FROM inv_minutes i WHERE i.shard = st.shard) ok, "
                    "(SELECT SUM(fail) FROM inv_minutes i WHERE i.shard = st.shard) fail, "
                    "(SELECT COUNT(*) FROM runs r WHERE r.shard = st.shard AND r.result = 'complete') done "
                    f"FROM stays st WHERE st.kind = 'pu' GROUP BY st.shard {having} ORDER BY {order} LIMIT 12"):
                ok, fail = r["ok"] or 0, r["fail"] or 0
                out.append({"shard_short": gamelog.parse_shard(r["shard"])["shard_short"], "region": r["region"],
                            "time_s": round(r["s"]), "visits": r["visits"], "last": r["last"], "disconnects": r["dcs"],
                            "missions_done": r["done"],
                            "inventory_fail_pct": round(100 * fail / (ok + fail), 1) if ok + fail >= 50 else None})
            return out

        builds = []
        for r in self._q(f"SELECT build, MIN(start) first, MAX(COALESCE(\"end\", start)) last, COUNT(*) stays, "
                         f"COUNT(DISTINCT shard) shards, SUM({dur}) s, "
                         "(SELECT COUNT(*) FROM disconnects d WHERE d.shard IN (SELECT shard FROM stays x "
                         "WHERE x.build = stays.build)) dcs FROM stays WHERE kind = 'pu' AND build IS NOT NULL "
                         "GROUP BY build ORDER BY first DESC LIMIT 12"):
            iv = self._q("SELECT SUM(ok) ok, SUM(fail) fail FROM inv_minutes WHERE shard IN "
                         "(SELECT DISTINCT shard FROM stays WHERE build = ?)", (r["build"],))[0]
            ok, fail = iv["ok"] or 0, iv["fail"] or 0
            builds.append({"build": r["build"], "first": r["first"], "last": r["last"], "time_s": round(r["s"]),
                           "stays": r["stays"], "shards": r["shards"], "disconnects": r["dcs"],
                           "drops_per_10h": round(r["dcs"] / (r["s"] / 36000), 2) if r["s"] > 3600 else None,
                           "inventory_fail_pct": round(100 * fail / (ok + fail), 1) if ok + fail >= 50 else None})

        # a shard whose instance fingerprint changed between two of your stays was replaced in between
        repl, known, last_by = [], 0, {}
        for r in self._q('SELECT shard, region, node, start, "end", end_reason FROM stays WHERE kind = \'pu\' '
                         "AND node IS NOT NULL ORDER BY start"):
            p = last_by.get(r["shard"])
            if p is not None:
                known += 1
                if p["node"] != r["node"]:
                    repl.append({"shard_short": gamelog.parse_shard(r["shard"])["shard_short"], "region": r["region"],
                                 "last_seen_old": p["end"] or p["start"], "first_seen_new": r["start"],
                                 "old_ended": p["end_reason"]})
            last_by[r["shard"]] = r
        inst = self._q("SELECT COUNT(*) n FROM (SELECT DISTINCT shard, node FROM stays WHERE kind = 'pu' "
                       "AND node IS NOT NULL)")[0]["n"]

        places = []
        for r in self._q('SELECT place, COUNT(*) visits, MAX(start) last FROM places GROUP BY place '
                         "ORDER BY visits DESC LIMIT 15"):
            iv = self._q("SELECT SUM(ok) ok, SUM(fail) fail FROM inv_minutes WHERE place = ?", (r["place"],))[0]
            ok, fail = iv["ok"] or 0, iv["fail"] or 0
            places.append({"place": r["place"], "visits": r["visits"], "last": r["last"],
                           "inventory_requests": ok + fail,
                           "inventory_fail_pct": round(100 * fail / (ok + fail), 1) if ok + fail >= 30 else None,
                           "disconnects": self._q("SELECT COUNT(*) n FROM disconnects WHERE place = ?",
                                                  (r["place"],))[0]["n"]})

        codes = [{"cause": r["cause"], "n": r["n"], "reason": r["reason"], "last": r["last"]} for r in self._q(
            "SELECT cause, COUNT(*) n, MAX(reason) reason, MAX(t) last FROM disconnects GROUP BY cause ORDER BY n DESC "
            "LIMIT 8")]

        since = now - days * 86400
        day = "date({}, 'unixepoch', 'localtime')"
        play = {r["d"]: r["s"] for r in self._q(
            f"SELECT {day.format('start')} d, SUM({dur}) s FROM stays WHERE kind = 'pu' AND start >= ? GROUP BY 1", (since,))}
        runs_d = {r["d"]: r for r in self._q(
            f"SELECT {day.format('ended')} d, COUNT(*) runs, SUM(result = 'complete') done, SUM(auec) earned, "
            "SUM(result = 'complete' AND auec IS NULL AND shared = 0) unmeasured "
            "FROM runs WHERE ended >= ? GROUP BY 1", (since,))}
        days_out = []
        for d in sorted(set(play) | set(runs_d), reverse=True):
            r = runs_d.get(d)
            days_out.append({"day": d, "play_s": round(play.get(d, 0)), "runs": r["runs"] if r else 0,
                             "complete": r["done"] if r else 0, "earned": r["earned"] if r else None,
                             "partial": bool(r and r["unmeasured"])})

        contracts = []
        for r in self._q("SELECT contract, MAX(title) title, COUNT(*) runs, SUM(result = 'complete') done, "
                         "SUM(result = 'fail') fail, SUM(result = 'abandon') abandon, MAX(ended) last "
                         "FROM runs WHERE contract IS NOT NULL AND shared = 0 GROUP BY contract ORDER BY runs DESC "
                         "LIMIT 15"):
            rows = self._q("SELECT dur_s, auec FROM runs WHERE contract = ? AND result = 'complete' AND shared = 0",
                           (r["contract"],))
            durs = [x["dur_s"] for x in rows if x["dur_s"]]
            pays = [x["auec"] for x in rows if x["auec"]]
            med_d, med_p = (statistics.median(durs) if durs else None), (statistics.median(pays) if pays else None)
            contracts.append({"contract": r["contract"], "title": r["title"], "runs": r["runs"], "complete": r["done"],
                              "fail": r["fail"], "abandon": r["abandon"], "last": r["last"],
                              "median_dur_s": round(med_d) if med_d else None,
                              "typical_auec": round(med_p) if med_p else None, "measured": len(pays)})

        flown = {r["class"]: r for r in self._q("SELECT class, COUNT(*) n, MAX(t) last FROM ship_uses GROUP BY class")}
        timed: dict = {}
        for r in self._q("SELECT class, role, SUM(seconds) s FROM seat_time GROUP BY class, role"):
            timed.setdefault(r["class"], {})[r["role"] or "other"] = r["s"]
        ships = []
        for c in set(flown) | set(timed):
            tm, fl = timed.get(c, {}), flown.get(c)
            ships.append({"class": c, "flights": fl["n"] if fl else 0, "last_flown": fl["last"] if fl else None,
                          "time_s": round(sum(tm.values())) if tm else None,
                          **{f"{k}_s": round(tm[k]) if k in tm else None for k in ("pilot", "gunner", "crew")}})
        ships.sort(key=lambda x: (-(x["time_s"] or 0), -x["flights"]))
        by_time = [x for x in ships if x["time_s"]][:8]
        ships = by_time + sorted((x for x in ships if x not in by_time), key=lambda x: -x["flights"])[:20 - len(by_time)]
        seats = [{"class": r["class"], "seat": r["seat"] or None, "role": r["role"] or None, "time_s": round(r["s"])}
                 for r in self._q("SELECT class, seat, role, SUM(seconds) s FROM seat_time GROUP BY class, seat, role "
                                  "ORDER BY s DESC LIMIT 15")]
        pu_s = tot["s"]
        return {
            "now": round(now, 3),
            "totals": {"first_seen": tot["first"], "game_s": round(game["s"]), "launches": game["n"],
                       "pu_s": round(pu_s), "arena_s": round(arena["s"]), "arena_matches": arena["n"],
                       "menu_s": round(max(0, game["s"] - pu_s - arena["s"])),
                       "connections": len(ses), "stays": tot["n"], "shards": tot["shards"], "disconnects": dcs,
                       "drops_per_10h": round(dcs / (pu_s / 36000), 2) if pu_s > 3600 else None,
                       "median_connection_s": round(statistics.median(ses)) if ses else None,
                       "longest_connection_s": round(max(ses)) if ses else None,
                       "runs": self._q("SELECT COUNT(*) n FROM runs")[0]["n"],
                       "blueprints": self._q("SELECT COUNT(*) n FROM blueprints")[0]["n"]},
            "session_ends": [{"reason": r["reason"], "n": r["n"]} for r in ends],
            "regions": regions,
            "shards_most_time": shard_rows("s DESC"),
            "shards_worst": shard_rows("CAST(dcs AS REAL) / MAX(s, 1) DESC", f"HAVING dcs > 0 AND SUM({dur}) > 1800"),
            "builds": builds, "places": places,
            "replacements": {"returns_checked": known, "replaced": len(repl), "instances": inst,
                             "recent": repl[::-1][:12]},
            "disconnect_codes": codes, "days": days_out, "contracts": contracts, "ships": ships, "seats": seats,
        }
