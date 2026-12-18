"""Resolved control states: action_state_map.json + one frame -> what each mapped action's button shows.

A Python port of the OpenDeck plugin's actionstate.js (stateFor, litFor, cautionFor, actionState and the
MODE_CAP capability gate). The semantics match that file, JS quirks included (number formatting,
`String()` of labels, falsy checks), so a client can show the bridge's answer instead of resolving it
again. One addition: a group's `caution_unless: {path, equals}` turns its caution off while the frame
value at `path` equals `equals` (gear DOWN is a caution in flight, not while landed).
docs/telemetry/action-state-map.md. Pure functions: map + frame + capabilities in, plain dicts out.
Reading state never sends an action.
"""
import math
import re
from decimal import ROUND_HALF_UP, Decimal

ANN_LABEL = {"NOMINAL": "NOM", "OFF": "OFF", "MINOR_ON": "MINOR", "MINOR_FLASHING": "MINOR!",
             "MAJOR_ON": "MAJOR", "MAJOR_FLASHING": "MAJOR!"}
VEHICLE_ROOTS = re.compile(r"^(vehicle|weapons|turret|force_feedback)\.")
# Operator modes the game answers OK to even on ships without the hardware: gated by game data.
MODE_CAP = {"v_set_mining_mode": "mining", "v_set_salvage_mode": "salvage", "v_set_refuel_mode": "refuel",
            "v_set_scan_mode": "scan", "v_set_quantum_mode": "quantum", "v_set_guns_mode": "guns"}
ALERT_MODES = ("auto", "on", "off", "never")
TEXT_MAX = 24

_UNDEF = object()  # JS `undefined` (a missing key), as opposed to JSON null (None)


def _unknown():
    return {"known": False, "on": None, "key": None, "label": None}


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) < 1e30


def _truthy(v) -> bool:
    """JS truthiness."""
    if v is _UNDEF or v is None or v is False:
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v != 0 and v == v
    if isinstance(v, str):
        return v != ""
    return True


def js_num(v) -> str:
    """JS String(number) (Number::toString: shortest round-trip digits, exponent below 1e-6 / from 1e21)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    v = float(v)
    if v != v:
        return "NaN"
    if math.isinf(v):
        return "Infinity" if v > 0 else "-Infinity"
    if v == 0:
        return "0"
    sign = "-" if v < 0 else ""
    _, digits, exp = Decimal(repr(abs(v))).as_tuple()
    ds = "".join(map(str, digits)).rstrip("0") or "0"
    n = len(digits) + exp      # value = 0.<digits> * 10**n
    k = len(ds)
    if k <= n <= 21:
        return sign + ds + "0" * (n - k)
    if 0 < n <= 21:
        return sign + ds[:n] + "." + ds[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + ds
    e = n - 1
    mant = ds if k == 1 else ds[0] + "." + ds[1:]
    return f"{sign}{mant}e{'+' if e >= 0 else '-'}{abs(e)}"


def js_str(v) -> str:
    """JS String(x) for JSON-ish values."""
    if v is _UNDEF:
        return "undefined"
    if v is None:
        return "null"
    if isinstance(v, str):
        return v
    if isinstance(v, (bool, int, float)):
        return js_num(v)
    if isinstance(v, list):
        return ",".join("" if x is None or x is _UNDEF else js_str(x) for x in v)
    return "[object Object]"


def _to_fixed(v: float, d: int) -> str:
    """JS Number.prototype.toFixed: exact binary value, ties away from zero, sign kept only below zero."""
    if abs(v) >= 1e21:
        return js_num(v)
    s = format(Decimal(abs(v)).quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP), "f")
    return ("-" + s) if v < 0 else s


def _js_round(x: float) -> float:
    """JS Math.round: nearest integer, ties toward +infinity."""
    r = math.floor(x)
    return float(r + 1 if x - r >= 0.5 else r)


def _strip(v, prefix):
    return v[len(prefix):] if isinstance(v, str) and _truthy(prefix) and isinstance(prefix, str) \
        and v.startswith(prefix) else v


def _get(cur, p):
    if isinstance(cur, dict):
        return cur.get(p, _UNDEF)
    if isinstance(cur, list):
        if p.isdigit() and (p == "0" or not p.startswith("0")):
            i = int(p)
            return cur[i] if i < len(cur) else _UNDEF
        if p == "length":
            return len(cur)
    return _UNDEF


def get_path(obj, path):
    """Dotted path; "a.b[*].c" returns {"many": [c of every element of b]}. Missing -> _UNDEF."""
    if not isinstance(path, str) or not path:
        return _UNDEF
    parts = path.split(".")
    cur = obj
    for i, p in enumerate(parts):
        if not isinstance(cur, (dict, list)):
            return _UNDEF
        if p.endswith("[*]"):
            lst = _get(cur, p[:-3])
            if not isinstance(lst, list):
                return _UNDEF
            rest = ".".join(parts[i + 1:])
            return {"many": [get_path(x, rest) if rest else x for x in lst]}
        cur = _get(cur, p)
    return cur


def _master_key(f):
    return _strip(get_path(f, "vehicle.state.master_mode.mode"), "VEHICLE_MASTER_MODE_")


def group_path(g, f):
    """The telemetry path a group reads right now (path_by_master picks by NAV/SCM; None = none applies)."""
    if not isinstance(g, dict):
        return None
    pbm = g.get("path_by_master")
    if _truthy(pbm) and isinstance(pbm, (dict, list)):
        if not isinstance(pbm, dict):
            return None
        v = pbm.get(js_str(_master_key(f)), _UNDEF)
        return v if _truthy(v) else None
    p = g.get("path", _UNDEF)
    return p if _truthy(p) else None


def _read_group(g, f):
    p = group_path(g, f)
    v = get_path(f, p) if p else _UNDEF
    if (v is _UNDEF or v is None) and _truthy(g.get("alt_path")):
        v = get_path(f, g.get("alt_path"))
    return v


def fmt_value(fmt, v) -> str:
    if not isinstance(fmt, str) or not fmt:
        return js_num(_js_round(v * 10) / 10)

    def sub(m):
        return js_num(v) if m.group(1) is None else _to_fixed(v, int(m.group(1)))
    return re.sub(r"\{v(?::\.(\d+)f)?\}", sub, fmt)


def state_for(g, f) -> dict:
    """group + frame -> {known, on (bool|None), key, label, tone?, pending?}"""
    if not _truthy(g) or not _truthy(f):
        return _unknown()
    v = _read_group(g, f)
    labels = g.get("labels") if isinstance(g.get("labels"), list) else None

    def lab(i):
        src = labels if labels is not None else ["OFF", "ON"]
        return js_str(src[i] if i < len(src) else _UNDEF)

    def pair(on):
        return {"known": True, "on": on, "key": "ON" if on else "OFF", "label": lab(1 if on else 0)}

    kind = g.get("kind")
    if kind == "bool":
        if not isinstance(v, bool):
            return _unknown()
        st = pair((not v) if _truthy(g.get("invert")) else v)
    elif kind == "enum":
        key = _strip(v, g.get("prefix"))
        if not isinstance(key, str) or not key or key == "UNSPECIFIED":
            return _unknown()
        raw = g.get("labels")
        lm = raw if _truthy(raw) and isinstance(raw, dict) else {}
        on = g.get("on")
        st = {"known": True, "on": (key in on) if isinstance(on, list) else None, "key": key,
              "label": lm[key] if isinstance(lm.get(key), str) else key.replace("_", " ")}
    elif kind == "availability":
        if not isinstance(v, (dict, list)) or (
                not isinstance(_get(v, "enabled"), bool) and not isinstance(_get(v, "active"), bool)):
            return _unknown()
        en = _get(v, "enabled") is True
        ac = _get(v, "active") is True
        if _truthy(g.get("invert")):
            st = pair(not en)
        else:
            key = "ON" if ac else "ARMED" if en else "OFF"
            label = lab(1) if key == "ON" and labels is not None else \
                lab(0) if key == "OFF" and labels is not None else key
            st = {"known": True, "on": en or ac, "key": key, "label": label}
    elif kind == "annunciator":
        key = _strip(v, "ANNUNCIATOR_STATE_")
        if not isinstance(key, str) or not key or key == "UNSPECIFIED":
            return _unknown()
        st = {"known": True, "on": key != "OFF", "key": key, "label": ANN_LABEL.get(key) or key.replace("_", " "),
              "tone": "crit" if key.startswith("MAJOR") else "warn" if key.startswith("MINOR") else None}
    elif kind == "value":
        if not _is_num(v):
            return _unknown()
        st = {"known": True, "on": None, "key": None, "value": v, "label": fmt_value(g.get("format"), v)}
    elif kind == "any_bool":
        if not isinstance(v, dict) or not isinstance(v.get("many"), list):
            return _unknown()
        st = pair(any(x is True for x in v["many"]))
    else:
        return _unknown()
    sub = g.get("sub")
    if _truthy(sub) and isinstance(sub, dict) and _truthy(sub.get("path")) \
            and get_path(f, sub["path"]) is False and isinstance(sub.get("false_label"), str) and sub["false_label"]:
        st["label"] += " · " + sub["false_label"]
        st["pending"] = True
    return st


def glob_match(pat, name) -> bool:
    if not isinstance(pat, str):
        return False
    return name.startswith(pat[:-1]) if pat.endswith("*") else pat == name


def index_map(m) -> dict | None:
    """action_state_map.json -> {"by_action": {name: {"group", "spec"}}, "stateless": [...]}, or None for junk."""
    if not isinstance(m, dict) or not isinstance(m.get("groups"), list):
        return None
    stateless = [x for x in m["stateless"] if isinstance(x, str)] if isinstance(m.get("stateless"), list) else []
    by_action: dict = {}
    for g in m["groups"]:
        if not isinstance(g, dict) or not _truthy(g.get("actions")) or not isinstance(g.get("actions"), (dict, list)):
            continue
        acts = g["actions"]
        items = acts.items() if isinstance(acts, dict) else ((str(i), a) for i, a in enumerate(acts))
        for name, spec in items:
            if not any(glob_match(p, name) for p in stateless):
                by_action[name] = {"group": g, "spec": spec}
    return {"by_action": by_action, "stateless": stateless}


def lit_for(spec, st) -> bool:
    """Is the button "lit" (its action matches the current state)?"""
    if not st["known"]:
        return False
    if isinstance(spec, dict) and "active_when" in spec:
        w = spec["active_when"]
        return st["on"] is w if isinstance(w, bool) else (st["key"] == w and isinstance(w, str) == isinstance(st["key"], str))
    if spec in ("toggle", "on"):
        return st["on"] is True
    if spec == "off":
        return st["on"] is False
    return False  # cycle / show: value only


def caution_suppressed(g, frame) -> bool:
    """`caution_unless: {path, equals}`: the map's caution does not apply while that frame value equals `equals`."""
    cu = g.get("caution_unless") if isinstance(g, dict) else None
    if not isinstance(cu, dict) or not isinstance(cu.get("path"), str) or "equals" not in cu:
        return False
    v = get_path(frame, cu["path"]) if frame is not None else _UNDEF
    want = cu["equals"]
    if isinstance(v, bool) or isinstance(want, bool) or not isinstance(v, (int, float)):
        return v is not _UNDEF and type(v) is type(want) and v == want
    return isinstance(want, (int, float)) and v == want  # JS ===: 1 and 1.0 are the same number


def caution_for(g, st, alert="auto", frame=None) -> bool:
    """Is this state one the player normally does not want? alert: "auto" = the map's `caution` (and its
    `caution_unless`), "on" / "off" = the caller's own choice, "never" = no highlighting."""
    if not st["known"] or not isinstance(st["on"], bool):
        return False
    want = alert if alert in ("on", "off") else "" if alert == "never" else g.get("caution")
    if alert not in ("on", "off", "never") and caution_suppressed(g, frame):
        return False
    return st["on"] is True if want == "on" else st["on"] is False if want == "off" else False


def action_state(index, name, frame, caps=None, alert="auto") -> dict | None:
    """-> None when the action has no state mapping, else
    {text, tone: lit|muted|na|warn|crit|caution, lit, caution, unverified, group, on, nocap?, reason}.
    `on` and `reason` are bridge additions (actionstate.js has neither)."""
    by = index.get("by_action") if isinstance(index, dict) else None
    m = by.get(name) if isinstance(by, dict) and isinstance(name, str) else None
    cap = MODE_CAP.get(name) if isinstance(name, str) else None
    cc = caps.get("caps") if isinstance(caps, dict) else None
    lacks = bool(cap and isinstance(cc, dict) and cc.get(cap, _UNDEF) is False)
    if not m and not lacks:
        return None
    g = m["group"] if m else {"id": ""}
    unverified = g.get("verified", _UNDEF) is False

    def view(text, tone, lit=False, caution=False, on=None, reason=None):
        return {"text": js_str(text)[:TEXT_MAX], "tone": tone, "lit": lit, "caution": caution,
                "unverified": unverified, "group": js_str(g.get("id")) if _truthy(g.get("id")) else "",
                "on": on, "reason": reason}

    if not _truthy(frame):
        return view("NO DATA", "na", reason="no data")
    pbm = g.get("path_by_master")
    first = next(iter(pbm.values()), _UNDEF) if isinstance(pbm, dict) and pbm else _UNDEF
    path = group_path(g, frame) or (g.get("path") if _truthy(g.get("path")) else None) \
        or (first if _truthy(first) else None) or ""
    has_vehicle = isinstance(frame, dict) and isinstance(frame.get("vehicle"), (dict, list))
    if not has_vehicle and (cap or VEHICLE_ROOTS.search(js_str(path))):
        return view("NO SHIP", "na", reason="no ship")
    if lacks:
        return {**view(f"NO {cap.upper()}", "na", reason=f"no {cap}"), "unverified": False, "nocap": cap}
    st = state_for(g, frame)
    if not st["known"]:
        al = g.get("absent_label")
        return view(al if isinstance(al, str) and al else "N/A", "na", reason="absent")
    lit = lit_for(m["spec"], st)
    caution = caution_for(g, st, alert, frame)
    # an unwanted state outranks "lit": DOORS OPEN is amber even on the key that opened them
    tone = "caution" if caution else "lit" if lit else st.get("tone") or ("warn" if st.get("pending") else "muted")
    return view(st["label"], tone, lit and not caution, caution, on=st["on"])


def control_states(index, frame, caps=None) -> list[dict]:
    """Every mapped action (map order) -> {action_name, group, text, tone, on, lit, caution, verified,
    available, reason}. `available` is false when there is no data, no ship, the field is absent or game
    data says the ship lacks the capability; `reason` says which (null when available)."""
    out = []
    by = index.get("by_action") if isinstance(index, dict) else None
    for name in (by if isinstance(by, dict) else {}):
        v = action_state(index, name, frame, caps)
        if v is None:
            continue
        out.append({"action_name": name, "group": v["group"], "text": v["text"], "tone": v["tone"], "on": v["on"],
                    "lit": v["lit"], "caution": v["caution"], "verified": not v["unverified"],
                    "available": v["reason"] is None, "reason": v["reason"]})
    return out
