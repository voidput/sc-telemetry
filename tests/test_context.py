"""Debounced game context (sctelemetry/context.py). Synthetic frames, injected time."""
from sctelemetry import context as cx


def actor(loco="ON_FOOT", role="UNSPECIFIED"):
    return {"state": {"locomotion": f"ACTOR_LOCOMOTION_STATE_{loco}", "crew_role": f"ACTOR_CREW_ROLE_{role}"}}


def seated(role="PILOT", name="TEST_Ship_000000000001", cls="TEST_Ship", typ="SPACESHIP", master="SCM", **rest):
    vs = {"name": name, "type": f"VEHICLE_TYPE_{typ}", "master_mode": {"mode": f"VEHICLE_MASTER_MODE_{master}"}}
    if cls is not None:
        vs["class_name"] = cls
    return {"actor": actor("SEATED", role), "vehicle": {"state": vs}, **rest}


ON_FOOT = {"actor": actor()}


def mode(frame, live=True, memo=None):
    return cx.context_of(frame, live, memo)["ctx"]


def test_context_of_modes():
    assert mode(ON_FOOT, live=False)["mode"] == "offline"
    assert mode({"game": {"state": "GAME_STATE_LOADING"}, "actor": actor()})["mode"] == "loading"
    assert mode({"game": {"state": "GAME_STATE_FRONT_END"}})["mode"] == "menu"
    assert mode({"game": {"state": "GAME_STATE_IN_GAME"}})["mode"] == "loading"   # no actor yet
    assert mode(ON_FOOT)["mode"] == "onfoot" and mode({"actor": actor("EVA")})["mode"] == "eva"
    assert mode({"actor": actor("SEATED")})["mode"] == "onfoot"                   # SEATED without a vehicle
    assert mode(seated()) == {"mode": "pilot", "vehicle_type": "ship", "ship": "TEST_Ship", "master": "scm"}
    assert mode(seated("GUNNER", master="NAVIGATION"))["master"] == "nav"
    assert mode(seated("UNSPECIFIED"))["mode"] == "crew"
    assert mode({"actor": actor(), "turret": {}})["mode"] == "gunner"
    ground = mode(seated(typ="GROUND", cls=None, name="TEST_Rover_000000000009"))
    assert ground == {"mode": "pilot", "vehicle_type": "ground", "ship": "TEST_Rover", "master": "scm"}
    assert mode(seated(cls=None, name="TEST_Rover_00000009"))["ship"] == "TEST_Rover"   # 8-digit entity id


def test_role_sticks_for_the_same_vehicle_only():
    memo = {"role": "pilot", "vehicle_name": "TEST_Ship_000000000001"}
    r = cx.context_of(seated("UNSPECIFIED"), True, memo)
    assert r["ctx"]["mode"] == "pilot" and r["strong"] is False and r["role"] == "pilot"
    r = cx.context_of(seated("UNSPECIFIED", name="TEST_Other_000000000002"), True, memo)
    assert r["ctx"]["mode"] == "crew" and r["role"] == ""


def test_tracker_holds_new_context_and_keeps_role_after_seat_entry():
    t = cx.ContextTracker()
    assert t.view() == {"mode": "offline", "vehicle_type": None, "ship": None, "master": None, "since": None}
    r = t.update(ON_FOOT, True, [], 100.0)
    assert r["changed"] and r["context"]["mode"] == "onfoot" and r["context"]["since"] == 100.0
    assert t.update(seated(), True, [], 101.0)["context"]["mode"] == "onfoot"     # candidate
    assert t.update(seated(), True, [], 102.4)["context"]["mode"] == "onfoot"     # 1.4 s: still held
    r = t.update(seated(), True, [], 102.6)
    assert r["changed"] and r["context"]["mode"] == "pilot" and r["context"]["since"] == 102.6
    # crew_role drops to UNSPECIFIED for a few frames: same vehicle -> pilot stays, nothing changes
    for i in range(5):
        r = t.update(seated("UNSPECIFIED"), True, [], 103.0 + i)
        assert not r["changed"] and r["context"]["mode"] == "pilot"


def test_tracker_offline_waits_longer_and_idle_states_apply_at_once():
    t = cx.ContextTracker()
    t.update(ON_FOOT, True, [], 0.0)
    assert t.update(None, False, [], 1.0)["context"]["mode"] == "onfoot"
    assert t.update(None, False, [], 5.9)["context"]["mode"] == "onfoot"
    assert t.update(None, False, [], 6.1)["context"]["mode"] == "offline"
    assert t.update(ON_FOOT, True, [], 6.2)["context"]["mode"] == "onfoot"         # offline -> anything: at once
    t.update({"game": {"state": "GAME_STATE_LOADING"}}, True, [], 7.0)
    assert t.update({"game": {"state": "GAME_STATE_LOADING"}}, True, [], 8.6)["context"]["mode"] == "loading"
    assert t.update({"game": {"state": "GAME_STATE_FRONT_END"}}, True, [], 8.7)["context"]["mode"] == "menu"
    assert t.update(ON_FOOT, True, [], 8.8)["context"]["mode"] == "onfoot"


def test_tracker_fast_path_after_enter_seat_event():
    t = cx.ContextTracker()
    t.update(ON_FOOT, True, [{"id": 1, "type": "GAME_EVENT_TYPE_ACTOR_SPAWN"}], 0.0)  # baseline: old events ignored
    evs = [{"id": 2, "type": "GAME_EVENT_TYPE_ACTOR_ENTER_SEAT"}, {"id": 1, "type": "GAME_EVENT_TYPE_ACTOR_SPAWN"}]
    r = t.update(seated(), True, evs, 10.0)
    assert r["changed"] and r["context"]["mode"] == "pilot"
    # leaving: the seat event opens an "unseated" window, SEATED locomotion without a vehicle counts as strong
    evs = [{"id": 3, "type": "GAME_EVENT_TYPE_ACTOR_LEAVE_SEAT"}] + evs
    r = t.update({"actor": actor("SEATED")}, True, evs, 20.0)
    assert r["changed"] and r["context"]["mode"] == "onfoot"


def test_fast_path_never_commits_menu_or_loading():
    t = cx.ContextTracker()
    t.update(seated(), True, [{"id": 1, "type": "GAME_EVENT_TYPE_ACTOR_SPAWN"}], 0.0)
    evs = [{"id": 2, "type": "GAME_EVENT_TYPE_ACTOR_DEAD"}, {"id": 1, "type": "GAME_EVENT_TYPE_ACTOR_SPAWN"}]
    menu = {"game": {"state": "GAME_STATE_FRONT_END"}}
    assert t.update(menu, True, evs, 10.0)["context"]["mode"] == "pilot"   # inside the fast window: still held
    assert t.update(menu, True, evs, 11.4)["context"]["mode"] == "pilot"
    assert t.update(menu, True, evs, 11.6)["context"]["mode"] == "menu"    # the normal 1.5 s hold


def test_new_events_baseline_and_restart():
    assert cx.new_events([{"id": 5, "type": "X"}], None) == ([], 5)
    assert cx.new_events([{"id": 6, "type": "GAME_EVENT_TYPE_Y"}, {"id": 5, "type": "X"}], 5) == (["Y"], 6)
    assert cx.new_events([{"id": 1, "type": "Z"}], 6) == ([], 1)       # bridge restarted: ids start again
    assert cx.new_events("junk", 3) == ([], 3)
