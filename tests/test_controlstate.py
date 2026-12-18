"""Resolved control states (sctelemetry/controlstate.py): unit cases, caution_unless, and a cross-check
against the OpenDeck plugin's actionstate.js run in node on the same synthetic frames. Synthetic data only."""
import json
import pathlib
import shutil
import subprocess

import pytest

from sctelemetry import controlstate as cs

PKG = pathlib.Path(__file__).resolve().parents[1] / "sctelemetry"
MAP = json.loads((PKG / "data" / "action_state_map.json").read_text(encoding="utf-8"))
IDX = cs.index_map(MAP)
NODE = shutil.which("node")
ACTIONSTATE_JS = (pathlib.Path.home() / "git" / "sctelemetry-opendeck" / "tools.starorg.sctelemetry.sdPlugin"
                  / "actionstate.js")

P = "VEHICLE_COMPONENT_DEPLOYMENT_STATE_"


def ship(vs=None, **rest):
    return {"vehicle": {"state": {"class_name": "TEST_Ship", **(vs or {})}}, **rest}


def av(en, ac):
    return {"enabled": en, "active": ac}


def view(name, frame, caps=None):
    v = cs.action_state(IDX, name, frame, caps)
    return None if v is None else (v["text"], v["tone"], v["lit"], v["caution"])


def test_bool_enum_and_caution_outranks_lit():
    on, off = ship({"lights_enabled": True}), ship({"lights_enabled": False})
    assert view("v_lights", on) == ("ON", "lit", True, False)
    assert view("v_lights_off", off) == ("OFF", "lit", True, False)
    pw = ship({"power": {"shield_generators": False}})
    assert view("v_power_set_shields_off", pw) == ("OFF", "caution", False, True)  # lit, but caution wins
    doors = ship({"doors": {"open_state": "DOOR_OPEN_STATE_OPENED"}})
    assert view("v_open_all_doors", doors) == ("OPEN", "caution", False, True)
    assert view("v_open_all_doors", ship()) == ("N/A", "na", False, False)


def test_gear_caution_unless_landed():
    fly = ship({"flight": {"state": {"gear": P + "DEPLOYED", "is_landed": False}}})
    landed = ship({"flight": {"state": {"gear": P + "DEPLOYED", "is_landed": True}}})
    up = ship({"flight": {"state": {"gear": P + "RETRACTED", "is_landed": False}}})
    no_flag = ship({"flight": {"state": {"gear": P + "DEPLOYED"}}})
    assert view("v_toggle_landing_system", fly) == ("DOWN", "caution", False, True)
    assert view("v_toggle_landing_system", landed) == ("DOWN", "lit", True, False)
    assert view("v_deploy_landing_system", landed) == ("DOWN", "lit", True, False)
    assert view("v_retract_landing_system", up) == ("UP", "lit", True, False)
    assert view("v_toggle_landing_system", no_flag)[3] is True  # "not true" includes missing
    g = next(x for x in MAP["groups"] if x["id"] == "gear")
    st = cs.state_for(g, landed)
    assert cs.caution_for(g, st, "on", landed) is True       # a key's own choice ignores caution_unless
    assert cs.caution_for(g, st, "never", fly) is False


def test_caution_unless_compares_like_js_strict_equals():
    g = {"caution": "on", "caution_unless": {"path": "x", "equals": 1}}
    assert cs.caution_suppressed(g, {"x": 1.0}) and not cs.caution_suppressed(g, {"x": True})
    assert not cs.caution_suppressed(g, {"x": "1"}) and not cs.caution_suppressed(g, {})
    assert not cs.caution_suppressed({"caution_unless": {"path": "x"}}, {"x": 1})  # no `equals`: ignored


def test_no_data_no_ship_capability_and_absent():
    caps = {"caps": {"mining": False, "salvage": True}}
    assert view("v_lights", None) == ("NO DATA", "na", False, False)
    assert view("v_lights", {}) == ("NO SHIP", "na", False, False)
    assert view("v_set_mining_mode", {"actor": {}}, caps) == ("NO SHIP", "na", False, False)
    v = cs.action_state(IDX, "v_set_mining_mode", ship(), caps)
    assert (v["text"], v["nocap"], v["unverified"], v["reason"]) == ("NO MINING", "mining", False, "no mining")
    assert view("v_set_salvage_mode", ship(), caps) == ("N/A", "na", False, False)
    assert cs.action_state(IDX, "emote_wave", ship(), caps) is None
    assert cs.action_state(IDX, "not_mapped", ship(), caps) is None


def test_value_format_and_js_numbers():
    assert cs.fmt_value("peak {v:.1f} G", 12.25) == "peak 12.3 G"  # toFixed: ties away from zero
    assert cs.fmt_value("{v}", 3.0) == "3" and cs.fmt_value("{v}", 1e-7) == "1e-7"
    assert cs.fmt_value(None, -0.04) == "0" and cs.fmt_value(None, 2.45) == "2.5"
    assert cs.js_num(1.5e17) == "150000000000000000" and cs.js_num(0.00001) == "0.00001"
    g = ship({"flight": {"instruments": {"g_meter": {"max": 3.4028235e38}}}})
    assert view("v_ifcs_reset_gmeter_max", g) == ("N/A", "na", False, False)  # FLT_MAX is "absent"


def test_control_states_list_shape():
    frame = ship({"lights_enabled": True})
    out = cs.control_states(IDX, frame, {"caps": {"mining": False}})
    names = [c["action_name"] for c in out]
    assert names == list(IDX["by_action"]) and len(names) == len(set(names))
    by = {c["action_name"]: c for c in out}
    assert by["v_lights"] == {"action_name": "v_lights", "group": "lights", "text": "ON", "tone": "lit", "on": True,
                              "lit": True, "caution": False, "verified": True, "available": True, "reason": None}
    assert by["v_set_mining_mode"]["available"] is False and by["v_set_mining_mode"]["reason"] == "no mining"
    assert by["v_vtol_on"]["available"] is False and by["v_vtol_on"]["reason"] == "absent"
    assert by["v_vtol_on"]["verified"] is False and by["v_vtol_on"]["on"] is None
    assert all(c["available"] is False and c["reason"] == "no data" for c in cs.control_states(IDX, None))
    assert cs.control_states(None, frame) == [] and cs.index_map({"groups": "x"}) is None


# ---- cross-check against actionstate.js ----------------------------------------------------------

CROSS_FRAMES = [
    None,
    {},
    {"actor": {"state": {"operator_mode": "ACTOR_OPERATOR_MODE_MINING"}}},
    ship({"lights_enabled": True, "master_mode": {"mode": "VEHICLE_MASTER_MODE_NAVIGATION", "spooled": False},
          "flight": {"state": {"gear": P + "DEPLOYED", "is_landed": False, "vtol": P + "DEPLOYING"},
                     "settings": {"ifcs_g_safe": av(False, False), "ifcs_coupled": av(False, False),
                                  "ifcs_esp": av(True, True), "advanced_hud_enabled_nav": True,
                                  "advanced_hud_enabled_scm": False, "ifcs_speed_limiter": av(True, False)},
                     "instruments": {"g_meter": {"max": 12.25}}},
          "power": {"powerplants": True, "shield_generators": False, "engines": True, "weapons": False},
          "annunciators": {"qdrv": "ANNUNCIATOR_STATE_MINOR_FLASHING", "radr": "ANNUNCIATOR_STATE_NOMINAL"},
          "doors": {"open_state": "DOOR_OPEN_STATE_OPENED", "lock_state": "DOOR_LOCK_STATE_UNLOCKED"}},
         weapons={"settings": {"gimbals_locked": True, "use_lag_pips": False},
                  "weapons": [{"ready_to_fire": False}, {"ready_to_fire": True}]},
         actor={"state": {"operator_mode": "ACTOR_OPERATOR_MODE_SALVAGE"}}),
    ship({"master_mode": {"mode": "VEHICLE_MASTER_MODE_SCM", "spooled": True},
          "flight": {"state": {"gear": P + "RETRACTING", "is_landed": False},
                     "settings": {"advanced_hud_enabled_scm": True, "ifcs_g_safe": av(True, True)},
                     "instruments": {"g_meter": {"max": 3.4028235e38}}},
          "annunciators": {"qdrv": "ANNUNCIATOR_STATE_MAJOR_ON", "radr": "ANNUNCIATOR_STATE_UNSPECIFIED"},
          "doors": {"open_state": "DOOR_OPEN_STATE_CLOSED", "lock_state": "DOOR_LOCK_STATE_LOCKED"}},
         weapons={"weapons": []}, turret={"light_amplification": True}),
    ship({"flight": {"state": {"gear": P + "UNSPECIFIED"}, "instruments": {"g_meter": {"max": 0.125}}}},
         actor={"state": {"operator_mode": "ACTOR_OPERATOR_MODE_QUANTUM_NAVIGATION"}}),
]
CROSS_CAPS = [None, {"caps": {"mining": False, "salvage": True, "guns": False}}]
LANDED = ship({"flight": {"state": {"gear": P + "DEPLOYED", "is_landed": True}}})


def run_js(frames, caps_list):
    js = (f"const A = require({json.dumps(str(ACTIONSTATE_JS))});\n"
          f"const MAP = {json.dumps(MAP)};\nconst IDX = A.indexMap(MAP);\n"
          f"const FR = {json.dumps(frames)};\nconst CAPS = {json.dumps(caps_list)};\n"
          "const out = [];\n"
          "for (const f of FR) for (const c of CAPS) { const row = {};\n"
          "  for (const n of Object.keys(IDX.byAction)) { const v = A.actionState(IDX, n, f, c);\n"
          "    row[n] = v && [v.text, v.tone, v.lit, v.caution, v.unverified, v.group, v.nocap || null]; }\n"
          "  out.push(row); }\n"
          "process.stdout.write(JSON.stringify(out));\n")
    r = subprocess.run([NODE, "-e", js], check=False, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def run_py(frames, caps_list):
    out = []
    for f in frames:
        for c in caps_list:
            row = {}
            for n in IDX["by_action"]:
                v = cs.action_state(IDX, n, f, c)
                row[n] = v and [v["text"], v["tone"], v["lit"], v["caution"], v["unverified"], v["group"],
                                v.get("nocap")]
            out.append(row)
    return out


needs_js = pytest.mark.skipif(NODE is None or not ACTIONSTATE_JS.is_file(),
                              reason="node or the OpenDeck plugin's actionstate.js not available")


@needs_js
def test_python_resolver_matches_actionstate_js():
    js, py = run_js(CROSS_FRAMES, CROSS_CAPS), run_py(CROSS_FRAMES, CROSS_CAPS)
    assert len(js) == len(py) == len(CROSS_FRAMES) * len(CROSS_CAPS)
    for i, (a, b) in enumerate(zip(js, py)):
        assert a == b, f"case {i}: " + json.dumps({k: [a[k], b[k]] for k in a if a[k] != b.get(k)})
    # the frames reach every state kind, so the comparison means something
    texts = {r[n][0] for r in py for n in r if r[n]}
    assert {"NO DATA", "NO SHIP", "NO MINING", "DOWN", "NAV · SPOOLING", "peak 12.3 G", "MINOR!", "MAJOR", "GUNS",
            "DECOUPLED", "OPEN", "SALVAGE", "N/A", "ARMED", "peak 0.1 G"} <= texts
    assert any(r[n] and r[n][3] for r in py for n in r)  # some caution


@needs_js
def test_caution_unless_matches_actionstate_js():
    """actionstate.js reads caution_unless too: gear DOWN is no caution while landed, on both sides, and
    is one as soon as is_landed is false, missing or not exactly true."""
    not_landed = [ship({"flight": {"state": {"gear": P + "DEPLOYED", **extra}}})
                  for extra in ({"is_landed": False}, {}, {"is_landed": None}, {"is_landed": 1})]
    frames = [LANDED, *not_landed]
    js, py = run_js(frames, [None]), run_py(frames, [None])
    assert js == py
    assert py[0]["v_toggle_landing_system"][:4] == ["DOWN", "lit", True, False]
    assert all(r["v_toggle_landing_system"][:4] == ["DOWN", "caution", False, True] for r in py[1:])
