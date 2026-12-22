"""Missions fold, history store, cooldowns, health and payouts. All lines are synthetic (fake ids and names)."""
import json

from sctelemetry import gamelog as gl
from sctelemetry import missions as ms

M1 = "11111111-aaaa-4bbb-8ccc-000000000001"
M2 = "22222222-aaaa-4bbb-8ccc-000000000002"
BASE = 1767261600.0  # 2026-01-01T10:00:00Z


def ts(sec):
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"<2026-01-01T{10 + h:02d}:{m:02d}:{s:02d}.000Z> "


def accept(sec, mid, title="Test Bounty", contract="Test_Bounty_Easy_0", pre="Contract Accepted:  "):
    return [ts(sec) + f'[Notice] <SHUDEvent_OnNotification> Added notification "{pre}{title}: " [3] to queue. '
            f"New queue size: 1, MissionId: [{mid}], ObjectiveId: [] [Team_X][Missions]",
            ts(sec) + "[Notice] <CLocalMissionPhaseMarker::CreateMarker> Creating objective marker: missionId "
            f"[{mid}], generator name [Test_Generator], contract [{contract}], contractDefinitionId[x], objectiveId [y]",
            ts(sec) + "[Notice] <CommsNotifications> SendCommsNotification +Missions.Organization.Navy.Tester,"
            f"Missions.MissionType.Bounty,Missions.CommsNotifications.MissionAccept - [x] - Mission: [{mid}], "
            "Player: TestPilot_1[1] [Team_X]"]


def end(sec, mid, ct="Complete"):
    return [ts(sec) + f"[Notice] <EndMission> Ending mission for player. MissionId[{mid}] Player[TestPilot_1] "
            f"PlayerId[1] CompletionType[{ct}] Reason[Mission Ended] [Team_X]"]


def join(sec, shard="pub_euw1b_1_010"):
    return [ts(sec) + f"[Notice] <Join PU> address[192.0.2.7] port[64000] shard[{shard}] locationId[-1] [Team_X]"]


def fold(st, lines):
    for line in lines:
        ev = gl.parse_line(line)
        if ev:
            st.on_session_event(ev)
        else:
            st.feed(line)
    return st


def test_parse_never_captures_player():
    for line in accept(0, M1) + end(60, M1):
        ev = ms.parse(line)
        assert ev and "TestPilot_1" not in json.dumps(ev)
    assert ms.parse(ts(0) + "<Something> unrelated MissionId") is None


def test_title_markup_and_contract_name():
    assert ms.clean_title(" <EM4>[BP]</EM4> Clear the Bunker <EM4>[5 Rep]</EM4>: ") == ("Clear the Bunker [5 Rep]", True)
    assert ms.contract_name("Test_Bounty_Easy_12") == "Test_Bounty_Easy"


def test_active_then_run_and_public_shape():
    st = fold(ms.MissionsState(), join(0) + accept(10, M1))
    st.feed(ts(12) + '<SHUDEvent_OnNotification> Added notification "New Objective: Go there: " [4] to queue. '
            f"New queue size: 1, MissionId: [{M1}], ObjectiveId: [o1]")
    for oid, state in (("o1", "COMPLETED"), ("o2", "INPROGRESS"), ("phase_x", "INPROGRESS")):
        st.feed(ts(13) + f"<ObjectiveUpserted> Received ObjectiveUpserted push message for: mission_id {M1} - "
                f"objective_id {oid} - state MISSION_OBJECTIVE_STATE_{state} - created 1 - flags=ShowInLog")
    pub = st.public(now=BASE + 20)
    (a,) = pub["active"]
    assert a["title"] == "Test Bounty" and a["contract"] == "Test_Bounty_Easy" and a["type"] == "Bounty"
    assert a["giver"] == "Tester" and a["objective"] == "Go there"
    assert (a["objectives_done"], a["objectives_total"]) == (1, 2)
    assert M1 not in json.dumps(pub) and a["key"] == ms.key_of(M1)
    assert pub["server"]["shard_short"] == "EUW1B · 010" and pub["server"]["seen_before"] is False

    fold(st, end(70, M1))
    pub = st.public(now=BASE + 80)
    assert pub["active"] == []
    (r,) = pub["recent"]
    assert r["result"] == "complete" and r["dur_s"] == 60.0 and r["key"] == a["key"] and r["auec"] is None
    assert pub["server"]["missions_done_here"] == 1


def test_shared_contract_has_no_cooldown():
    st = ms.MissionsState(cooldowns={"Test_Bounty_Easy": {"cooldown_min": 10.0, "latest_min": 15.0}})
    fold(st, accept(0, M1, pre="Contract Shared: ")[:1] + accept(5, M1) + end(60, M1) + accept(100, M2) + end(160, M2))
    pub = st.public(now=BASE + 170)
    assert [r["shared"] for r in pub["recent"]] == [False, True]
    (c,) = pub["cooldowns"]
    assert c["last_end"] == BASE + 160 and c["due"] == BASE + 160 + 600 and c["latest"] == BASE + 160 + 900
    assert c["basis"] == "config" and c["key"] == ms.key_of(M2)


def test_observed_cooldown_needs_samples():
    st, lines = ms.MissionsState(), []
    for n in range(4):  # ends at +60, re-accepted 300 s later
        mid = f"{n:08d}-aaaa-4bbb-8ccc-000000000000"
        lines += accept(n * 360, mid) + end(n * 360 + 60, mid)
    fold(st, lines)
    (c,) = st.public(now=BASE + 3 * 360 + 70)["cooldowns"]
    assert c["basis"] == "observed" and c["due"] == c["last_end"] + 300 and c["latest"] is None


def test_store_is_idempotent_and_keeps_payout(tmp_path):
    lines = join(0) + accept(10, M1) + end(70, M1)
    st = fold(ms.MissionsState(ms.Store(tmp_path)), lines)
    assert st.on_balance(1000, BASE + 60) is None           # first sample: no jump
    assert st.on_balance(26000, BASE + 81) == 25000
    assert st.on_balance(27500, BASE + 90) is None          # each run credited once
    st2 = fold(ms.MissionsState(ms.Store(tmp_path)), lines)  # bridge restart replays the same log
    assert st2.store.runs[ms.key_of(M1)]["auec"] == 25000 and st2.store.shards == {"pub_euw1b_1_010": [BASE]}
    pub = st2.public(now=BASE + 100)
    assert pub["recent"][0]["auec"] == 25000
    assert pub["earnings"]["per_contract"] == {"Test_Bounty_Easy": {"typical": 25000, "measured": 1}}
    assert pub["earnings"]["session"]["earned"] == 25000 and pub["earnings"]["session"]["rate_h"] is None
    assert pub["earnings"]["session"]["partial"] is False
    none = fold(ms.MissionsState(), lines).public(now=BASE + 100)["earnings"]
    assert none["session"]["earned"] is None and none["today"]["earned"] is None
    assert "26000" not in json.dumps(pub)                    # the balance itself is never served


def test_jump_goes_to_the_latest_run_not_an_older_unpaid_one():
    st = fold(ms.MissionsState(), accept(10, M1) + end(70, M1) + accept(80, M2) + end(120, M2))
    st.on_balance(1000, BASE + 110)
    assert st.on_balance(4000, BASE + 125) == 3000           # M1 (ended 55 s ago, unpaid) is in the window too
    runs = st.store.runs
    assert runs[ms.key_of(M2)]["auec"] == 3000 and runs[ms.key_of(M1)]["auec"] is None
    assert st.on_balance(9000, BASE + 130) is None           # M2 is paid; the jump is not handed down to M1
    e = st.public(now=BASE + 140)["earnings"]
    assert e["session"]["earned"] == 6000 and e["session"]["partial"] is False  # M1 valued at the typical


def test_payout_survives_a_pause_in_balance_samples_and_ignores_zero():
    st = fold(ms.MissionsState(), accept(10, M1) + end(400, M1))
    st.on_balance(1000, BASE + 20)
    assert st.on_balance(0, BASE + 300) is None              # unset field, not "lost everything"
    assert st.on_balance(6000, BASE + 410) == 5000           # 390 s without a sample: still this run's payout
    assert st.store.runs[ms.key_of(M1)]["auec"] == 5000


def test_seen_before_counts_earlier_visits(tmp_path):
    store = ms.Store(tmp_path)
    store.add_visit("pub_euw1b_1_010", BASE - 86400)
    pub = fold(ms.MissionsState(store), join(0)).public(now=BASE + 5)
    assert pub["server"]["seen_before"] is True and pub["server"]["visits"] == 2
    assert pub["server"]["last_seen"] == BASE - 86400


def test_health_levels():
    st = fold(ms.MissionsState(), join(0))
    assert st.health(BASE + 10)["level"] == "ok"
    for n in range(10):
        st.feed(ts(20 + n) + "<Player Inventory Request Complete> Request[1] for 'TestPilot_1' [1] "
                f"Type[Store] Result[{'Failed' if n < 4 else 'Succeed'}] Item[0]")
    h = st.health(BASE + 40)
    assert h["level"] == "bad" and h["inventory_fail_pct"] == 40.0 and len(h["reasons"][0]) <= ms.REASON_MAX
    assert st.health(BASE + 40 + 400)["level"] == "ok"      # the window moved on
    fold(st, [ts(50) + '<Channel Disconnected> cause=30000 reason="Remote Disconnect - timed out" x '
              'gamerules="SC_Default" uptime_secs=100.0'])
    h = st.health(BASE + 60)
    assert h["last_disconnect"]["code"] == 30000 and h["disconnects_1h"] == 1 and h["level"] != "ok"
    assert ms.MissionsState().health(BASE)["level"] == "unknown"


def test_tracked_contract_overlay_and_telemetry_addr():
    st = fold(ms.MissionsState(), join(0) + accept(10, M1))
    st.feed(ts(1) + "<GRPC Server> x [sc.game.telemetry.v1.GameTelemetryService]: 127.0.0.1:2942 [Insecure]")
    assert st.telemetry_addr == "127.0.0.1:2942"
    frame = {"actor": {"state": {"uec_balance": "5", "tracked_contract": {"details": {
        "title": "Test Bounty", "current_objective": {"text": "Kill"}, "objectives_completed": 1,
        "objectives_total": 3}}}}, "game": {"debug": {"server": {"fps": 4.0}}}}
    pub = st.public(now=BASE + 20, frame=frame)
    a = pub["active"][0]
    assert a["tracked"] and a["objective"] == "Kill" and a["objectives_total"] == 3 and pub["source"]["grpc"]
    assert pub["server"]["health"]["server_fps"] == 4.0 and ms.balance_of(frame) == 5
    assert pub["tracked_contract"] == {"present": True, "has_details": True, "title": "Test Bounty",
                                       "objective": "Kill", "objectives_completed": 1, "objectives_total": 3,
                                       "ends_at_unix_ms": None}


def _tracked(details=None, revision=1):
    tc = {"revision": revision}
    if details is not None:
        tc["details"] = details
    return {"actor": {"state": {"tracked_contract": tc}}}


def test_tracked_three_valued():
    st = fold(ms.MissionsState(), join(0) + accept(10, M1))
    # nothing tracked: false, summary absent
    pub = st.public(now=BASE + 20, frame={"actor": {"state": {}}})
    assert pub["active"][0]["tracked"] is False and pub["tracked_contract"]["present"] is False
    assert st.public(now=BASE + 20)["tracked_contract"]["has_details"] is False      # no frame at all
    # the game tracks something but says nothing more: one active mission is still not a match
    pub = st.public(now=BASE + 20, frame=_tracked())
    assert pub["active"][0]["tracked"] is None and len(pub["active"]) == 1
    assert pub["tracked_contract"] == {"present": True, "has_details": False, "title": None, "objective": None,
                                       "objectives_completed": None, "objectives_total": None,
                                       "ends_at_unix_ms": None}
    # details naming another contract: this row false, a synthetic tracked row in front
    pub = st.public(now=BASE + 20, frame=_tracked({"contract_id": "", "title": "Other Job", "objectives_total": 0}))
    assert [a["tracked"] for a in pub["active"]] == [True, False] and pub["active"][0]["key"] == "tracked"
    assert pub["tracked_contract"]["objectives_total"] is None
    # empty details name nothing: null again
    pub = st.public(now=BASE + 20, frame=_tracked({"contract_id": "", "title": ""}))
    assert pub["active"][0]["tracked"] is None and pub["tracked_contract"]["has_details"] is True


def test_tracked_by_id_sets_expiry_from_ends_at():
    st = fold(ms.MissionsState(), join(0) + accept(10, M1, title="Log Title") + accept(12, M2, title="Second"))
    ends = int((BASE + 1800) * 1000)
    pub = st.public(now=BASE + 20, frame=_tracked({"contract_id": M1.upper(), "title": "Game Title",
                                                   "objectives_completed": 0, "objectives_total": 2,
                                                   "ends_at_unix_ms": str(ends)}))
    rows = {a["key"]: a for a in pub["active"]}
    a1, a2 = rows[ms.key_of(M1)], rows[ms.key_of(M2)]
    assert a1["tracked"] is True and a2["tracked"] is False and len(rows) == 2
    assert a1["expires"] == BASE + 1800 and a1["objectives_done"] == 0 and a1["objectives_total"] == 2
    assert pub["tracked_contract"]["ends_at_unix_ms"] == ends and pub["tracked_contract"]["objectives_completed"] == 0
    # junk end time: ignored, row keeps its game-data expiry (none here)
    pub = st.public(now=BASE + 20, frame=_tracked({"title": "Log Title", "ends_at_unix_ms": "soon"}))
    a1 = next(a for a in pub["active"] if a["tracked"])
    assert a1["key"] == ms.key_of(M1) and a1["expires"] is None and pub["tracked_contract"]["ends_at_unix_ms"] is None


def test_shard_fallback_reads_game_debug():
    st = ms.MissionsState()
    frame = {"game": {"shard_id": "wrong_place_1_001", "debug": {"shard_id": "pub_use1b_1_020"}}}
    assert st.public(now=BASE, frame=frame)["server"]["shard"] == "pub_use1b_1_020"
    assert st.public(now=BASE, frame={"game": {"debug": {"shard_id": ""}}})["server"]["shard"] is None
    fold(st, join(0))                                       # Game.log wins when it names one
    assert st.public(now=BASE + 5, frame=frame)["server"]["shard"] == "pub_euw1b_1_010"


def test_health_uses_game_debug_network_and_server():
    st = fold(ms.MissionsState(), join(0))
    base = st.health(BASE + 10)
    assert base["score"] == 100 and "ping_ms" not in base
    # absent / proto3 zero values never lower the score
    assert st.health(BASE + 10, net=ms.MissionsState.debug_net({"debug": {"network": {"ping_ms": 0.0}}}))["score"] == 100
    net = ms.MissionsState.debug_net({"debug": {"network": {"ping_ms": 450.0, "packet_loss_percent": 3.0},
                                                "server": {"max_frame_time_ms": 300.0, "hitch_count": 7}}})
    assert net == {"ping_ms": 450.0, "packet_loss_percent": 3.0, "server_max_frame_time_ms": 300.0,
                   "server_hitch_count": 7}
    h = st.health(BASE + 10, net=net)
    assert h["score"] == 100 - 15 - 8 - 8 and h["level"] == "degraded"
    assert h["server_hitch_count"] == 7 and h["ping_ms"] == 450.0
    assert any("ping" in r for r in h["reasons"]) and any("loss" in r for r in h["reasons"])
    pub = st.public(now=BASE + 10, frame={"game": {"debug": {"network": {"ping_ms": 250.0}}}})
    assert pub["server"]["health"]["score"] == 92 and pub["server"]["health"]["ping_ms"] == 250.0


def test_log_restart_clears_active_but_not_history():
    st = fold(ms.MissionsState(), join(0) + accept(10, M1) + end(70, M1) + accept(80, M2))
    fold(st, [ts(90) + "Log started on Thu Jan  1 10:01:30 2026"])
    pub = st.public(now=BASE + 100)
    assert pub["active"] == [] and pub["server"]["shard"] is None and len(pub["recent"]) == 1


def test_recent_rows_name_blueprints_received_after_completion():
    bp = lambda sec, name: [ts(sec) + f'[Notice] <SHUDEvent_OnNotification> Added notification "Received Blueprint: {name}: " '
                            "[4] to queue. New queue size: 1, MissionId: [], ObjectiveId: [] [Team_X][Missions]"]
    st = fold(ms.MissionsState(), join(0) + accept(10, M1) + end(70, M1) + bp(75, "Test Rifle") + bp(76, "Test Rifle")
              + accept(80, M2) + end(100, M2, "Abandon") + bp(200, "Late Print"))
    rows = {r["result"]: r["blueprints"] for r in st.public(now=BASE + 300)["recent"]}
    assert rows == {"complete": ["Test Rifle"], "abandon": []}        # by time: 60 s after a completed run, once per name


def test_mock_state_payload():
    pub = ms.mock_state().public()
    assert pub["available"] and pub["active"] and pub["cooldowns"] and pub["blueprints"]["total_session"] == 1


def test_codex_join_and_annotate():
    from sctelemetry import codex
    c = codex.Codex("LIVE", binary="x")
    c.index({"contracts": [{"debugName": "Test_Bounty_Easy", "blueprintRewards": [{"pool": "BP_Pool_A", "chance": 1.0}]},
                           {"debugName": "No_Rewards"}],
             "blueprintPools": [{"name": "bp_pool_a", "blueprints": [{"blueprint": "BP_CRAFT_One"},
                                                                     {"blueprint": "BP_CRAFT_Two"}]}],
             "blueprints": [{"recordName": "CraftingBlueprintRecord.BP_CRAFT_One", "id": "id-1", "produces": "Gun_One"},
                            {"recordName": "CraftingBlueprintRecord.BP_CRAFT_Two", "id": "id-2", "produces": "Gun_Two"}]})
    c.owned = {"id-1": "Gun One"}
    assert c.rewards("Test_Bounty_Easy") == {"total": 2, "owned": 1, "missing": ["Gun Two"]}
    assert c.rewards("No_Rewards") is None and c.owns_name("gun one") and not c.owns_name("Gun Two")
    pub = c.annotate(fold(ms.MissionsState(), accept(10, M1)).public(now=BASE + 20))
    assert pub["active"][0]["rewards"]["owned"] == 1 and pub["active"][0]["blueprint"] is True
    assert pub["blueprints"]["codex"]["available"] is True and pub["blueprints"]["codex"]["owned_total"] == 1


def test_session_block_counts_wallet_and_feed():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5) + accept(10, M1)
              + end(70, M1) + join(200, "pub_euw1b_1_020"))
    st.feed(ts(210) + '<SHUDEvent_OnNotification> Added notification "Standby, Local Emergency Services Are En '
            'Route: " [9] to queue. New queue size: 1, MissionId: [], ObjectiveId: []')
    st.on_balance(1000, BASE + 60)
    st.on_balance(4000, BASE + 72)      # payout of M1
    st.on_balance(3500, BASE + 80)
    st.on_balance(3400, BASE + 81)      # burst with the spend before it
    ses = st.public(now=BASE + 300, log_age_s=1.0)["session"]
    assert ses["start"] == BASE + 5 and ses["game_start"] == BASE and ses["play_s"] == 295 and ses["running"] is True
    series = ses["wallet"].pop("series")
    assert series == [[BASE + 60, 0], [BASE + 72, 3000], [BASE + 80, 2400], [BASE + 300, 2400]]
    assert ses["wallet"] == {"net": 2400, "income": 3000, "spent": 600, "partial": False}
    assert ses["missions"] == {"accepted": 1, "complete": 1, "fail": 0, "abandon": 0}
    assert ses["mission_income"] == 3000 and ses["shards"] == 2 and ses["deaths"] == 1
    feed = [(e["kind"], e["auec"]) for e in ses["events"]]
    assert ("spend", 600) in feed and ("income", 3000) in feed and feed.count(("spend", 600)) == 1
    assert [e["kind"] for e in ses["events"]][-3:] == ["end", "accept", "join"]
    assert any(e["text"] == "Payout: Test Bounty" for e in ses["events"])
    assert all(len(e["text"]) <= ms.EVENT_TEXT_MAX for e in ses["events"]) and "4000" not in json.dumps(ses)
    assert ms.MissionsState().public(now=BASE)["session"] is None


def test_wallet_sums_survive_a_bridge_restart_without_storing_the_balance(tmp_path):
    lines = [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5)
    st = fold(ms.MissionsState(ms.Store(tmp_path)), lines)
    st.on_balance(777000, BASE + 10)
    st.on_balance(778500, BASE + 20)
    assert "777" not in (tmp_path / "wallet-session.json").read_text() and "778500" not in (tmp_path / "wallet-session.json").read_text()
    st2 = fold(ms.MissionsState(ms.Store(tmp_path)), lines)       # restart, same game launch
    st2.on_balance(778500, BASE + 100)
    st2.on_balance(778000, BASE + 110)
    w = st2.public(now=BASE + 120, log_age_s=1.0)["session"]["wallet"]
    assert (w["net"], w["income"], w["spent"], w["partial"]) == (1000, 1500, 500, True)
    assert w["series"][:3] == [[BASE + 10, 0], [BASE + 20, 1500], [BASE + 110, 1000]]
    other = fold(ms.MissionsState(ms.Store(tmp_path)), [ts(900) + "Log started on Thu Jan  1 10:15:00 2026"])
    assert other._wallet["income"] == 0                             # another launch starts clean


def test_downsample_keeps_ends_and_extremes():
    pts = [[i, (i * 37) % 101] for i in range(1000)]
    out = ms.downsample(pts)
    assert len(out) <= ms.SERIES_POINTS and out[0] == pts[0] and out[-1] == pts[-1]
    assert max(v for _, v in out) == 100 and min(v for _, v in out) == 0
    assert [t for t, _ in out] == sorted(t for t, _ in out)


def test_gamedata_cooldowns_and_time_limit(tmp_path):
    f = tmp_path / "game-contracts.json"
    f.write_text(json.dumps({"_schema": "game-contracts@1", "_build": "1.2.3.4", "contracts": [
        {"debugName": "Test_Bounty_Easy", "title": "Test Bounty", "respawnTime": 5, "respawnTimeVariation": 2,
         "timeToComplete": 35, "availability": {"hasPersonalCooldown": True, "personalCooldownTime": 60,
                                                "personalCooldownTimeVariation": 5, "abandonedCooldownTime": 1,
                                                "abandonedCooldownTimeVariation": 1}},
        {"debugName": "No_Timer", "availability": {"hasPersonalCooldown": False}}]}))
    assert ms.gamedata_cooldowns([f], build="9.9.9.9") == ({}, None)        # another build: not used
    cds, src = ms.gamedata_cooldowns([tmp_path / "missing.json", f], build="1.2.3.4")
    e = cds["Test_Bounty_Easy"]
    assert src == str(f) and "No_Timer" not in cds
    assert (e["cooldown_min"], e["latest_min"], e["abandon_min"], e["abandon_latest_min"]) == (58.0, 72.0, 3.0, 9.0)
    st = fold(ms.MissionsState(cooldowns=cds), accept(0, M1) + end(60, M1) + accept(100, M2))
    pub = st.public(now=BASE + 110)
    assert pub["active"][0]["expires"] == BASE + 100 + 35 * 60 and pub["cooldowns"] == []   # active again
    fold(st, end(160, M2, "Abandon"))
    (c,) = st.public(now=BASE + 170)["cooldowns"]
    assert c["basis"] == "gamedata" and c["due"] == BASE + 160 + 180 and c["latest"] == BASE + 160 + 540


def test_own_ship_destroyed_goes_to_the_session_log():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5))
    st.is_own_ship = lambda eid: eid == "111111111111"
    line = ("[Notice] <Vehicle Destroyed> Vehicle '{e}' [1] class '{c}' (owner player [{o}], driver [0]) destroyed: "
            "reason [Combat] level [{a}] -> [{b}] flags [1] killer 'TestPilot_9' [77] authority [0]")
    st.feed(ts(10) + line.format(e="ANVL_Arrow_222222222222", c="ANVL_Arrow", o=0, a=0, b=2))   # someone else's
    st.feed(ts(20) + line.format(e="AEGS_Gladius_111111111111", c="AEGS_Gladius", o=5, a=0, b=1))
    st.feed(ts(30) + line.format(e="AEGS_Gladius_111111111111", c="AEGS_Gladius", o=5, a=1, b=2))
    ses = st.public(now=BASE + 40, log_age_s=1.0)["session"]
    assert (ses["ships_disabled"], ses["ships_lost"]) == (1, 1)
    ship = [e["text"] for e in ses["events"] if e["kind"] == "ship"]
    assert len(ship) == 2 and ship[0].startswith("Ship destroyed:") and ship[1].startswith("Ship disabled:")
    assert "TestPilot_9" not in json.dumps(ses) and "111111111111" not in json.dumps(ses)


def test_ship_view_lights_and_static_defence():
    from sctelemetry import shipcaps
    table = shipcaps.build_table({"vehicles": [{
        "recordName": "EntityClassDefinition.AEGS_Gladius", "displayName": "Aegis Gladius",
        "armor": {"health": 1232, "deflection": {"physical": 11, "energy": 9},
                  "damageMultiplier": {"physical": 0.8, "energy": 0.65, "distortion": 1}},
        "totals": {"shieldHealth": 4488, "shieldRegen": 852}, "hull": {"damageNormalization": 1650}}]})

    class Caps:
        def info(self, c):
            return {"display_name": table[c]["display_name"]} if c in table else None

        def defence(self, c):
            return table[c]["defence"] if c in table else None

    frame = {"vehicle": {"state": {"class_name": "AEGS_Gladius", "name": "AEGS_Gladius_1", "annunciators": {
        "shld": "ANNUNCIATOR_STATE_MAJOR_FLASHING", "hit": "ANNUNCIATOR_STATE_MINOR_ON", "pwr": "ANNUNCIATOR_STATE_NOMINAL"}}}}
    v = ms.ship_view(frame, Caps())
    assert v["name"] == "Aegis Gladius" and v["warning"] == "major"
    assert v["lights"] == {"power": "nominal", "shields": "major", "hit": "minor"}
    assert v["flashing"] == ["shields"]
    assert v["hull"] is None and v["shield"] is None                     # 4.10: not in the stream
    assert v["defence"]["armor_health"] == 1232 and v["defence"]["shield_health"] == 4488
    assert v["defence"]["armor_damage_multiplier"] == {"physical": 0.8, "energy": 0.65, "distortion": 1}
    frame["vehicle"]["state"].update(health=0.42, shields={"level": 0.9})
    v5 = ms.ship_view(frame, None)
    assert (v5["hull"], v5["shield"], v5["defence"]) == (0.42, 0.9, None)
    assert ms.ship_view({"actor": {}}, None) is None and ms.ship_view(None, None) is None


def test_ship_instruments_modes_and_vitals():
    frame = {"actor": {"state": {"locomotion": "ACTOR_LOCOMOTION_STATE_SEATED", "crew_role": "ACTOR_CREW_ROLE_PILOT"},
                       "vitals": {"heart_rate": 59.6, "health": {"current": 80.0, "max": 100.0},
                                  "oxygen": {"current": 1.0, "max": 1.0}, "hunger": {"current": 0.0, "max": 0.0},
                                  "thirst": {"current": 40.0, "max": 100.0}, "body_temperature": {"current": 36.54, "max": 100}}},
             "weapons": {"countermeasures": [{"type": "COUNTERMEASURE_TYPE_DECOY", "amount": 12},
                                             {"type": "COUNTERMEASURE_TYPE_NOISE", "amount": 3}]},
             "vehicle": {"state": {"class_name": "RSI_Perseus", "type": "VEHICLE_TYPE_SPACESHIP",
                                   "master_mode": {"mode": "VEHICLE_MASTER_MODE_NAVIGATION", "spooled": True},
                                   "shields": {"level": 0.5, "faces": [1.0, 0.25, 0.0, 1.0]},
                                   "power": {"shield_generators": True, "shield_emitters": True, "coolers": False},
                                   "flight": {"state": {"is_landed": False, "gear": "VEHICLE_COMPONENT_DEPLOYMENT_STATE_RETRACTED"},
                                              "instruments": {"speed": 212.6, "heading": 359.99, "altitude": 3.4028235e38,
                                                              "radar_altitude": 1500.4, "hydrogen_fuel": 0.5,
                                                              "quantum_fuel": 0.0, "boost": {"reserves": 0.8},
                                                              "g_meter": {"current": 1.2345, "max": 4.0}}}}}}
    v = ms.ship_view(frame)
    assert (v["role"], v["vehicle_type"], v["landed"], v["gear"], v["master"], v["spooled"]) == \
        ("pilot", "ship", False, "retracted", "nav", True)
    assert (v["speed"], v["heading"], v["altitude"], v["g"], v["g_peak"]) == (213, 359, 1500, 1.234, 4.0) or v["g"] == 1.235
    assert (v["hydrogen"], v["quantum"], v["boost"]) == (0.5, 0.0, 0.8)        # the pilot's empty tank is real
    assert v["shield_faces"] == [1.0, 0.25, 0.0, 1.0] and v["shields_on"] is True and v["power_off"] == ["coolers"]
    assert v["cm"] == {"decoy": 12, "noise": 3}
    assert ms.actor_mode(frame) == "pilot"
    assert ms.vitals_view(frame) == {"heart_rate": 60, "health": 0.8, "oxygen": 1.0, "temperature": 36.5,
                                      "hunger": None, "thirst": 0.4}

    frame["actor"]["state"]["crew_role"] = "ACTOR_CREW_ROLE_GUNNER"
    frame["vehicle"]["state"]["flight"]["instruments"].update(hydrogen_fuel=0.0, quantum_fuel=0.0)
    g = ms.ship_view(frame)
    assert g["role"] == "gunner" and g["hydrogen"] is None and g["quantum"] is None   # not reported for this seat
    frame["vehicle"]["state"].pop("master_mode")
    assert ms.ship_view(frame)["master"] is None and ms.ship_view(frame)["spooled"] is None

    foot = {"actor": {"state": {"locomotion": "ACTOR_LOCOMOTION_STATE_ON_FOOT"}, "vitals": {}}}
    fv = ms.flight_view(foot)
    assert fv["mode"] == "onfoot" and fv["ship"] is None and fv["vitals"]["heart_rate"] is None
    assert ms.flight_view(None)["mode"] is None


def test_leaving_the_pu_closes_open_contracts_but_a_shard_move_keeps_them():
    cds = {"Test_Bounty_Easy": {"cooldown_min": 5.0, "latest_min": 9.0, "basis": "gamedata", "limit_min": 10.0,
                                "title": "Data Title"}}
    st = fold(ms.MissionsState(cooldowns=cds), join(0) + accept(10, M1))
    fold(st, [ts(20) + "[Notice] <Update Shard Id> New Shard Id: pub_euw1b_1_020. Old Shard Id [Team_X]"])
    assert len(st.public(now=BASE + 30)["active"]) == 1                    # seamless move: still there
    fold(st, [ts(40) + '<Channel Disconnected> cause=30016 reason="Remote Disconnect - Player requested '
              'disconnect" x gamerules="SC_Default" uptime_secs=40.0'])
    pub = st.public(now=BASE + 50)
    assert pub["active"] == [] and pub["cooldowns"] == [] and pub["recent"] == [] and pub["server"]["shard"] is None
    assert pub["server"]["missions_this_visit"] == 0
    fold(st, join(90))
    assert st.public(now=BASE + 95)["server"]["missions_this_visit"] == 0   # new stay: nothing done yet
    # rejoin: the game logs the marker again -> the row is back, titled from game data
    fold(st, join(100) + [accept(110, M1)[1]])
    (a,) = st.public(now=BASE + 120)["active"]
    assert a["title"] == "Data Title" and a["expires"] == BASE + 110 + 600
    assert st.public(now=BASE + 110 + 600 + 301)["active"] == []           # past the time limit: dropped


def test_balance_only_with_opt_in():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5))
    st.on_balance(123456, BASE + 10)
    assert "balance" not in st.public(now=BASE + 20)["session"]["wallet"]
    assert "123456" not in json.dumps(st.public(now=BASE + 20))
    assert st.public(now=BASE + 20, show_balance=True)["session"]["wallet"]["balance"] == 123456


def test_arena_commander_is_not_a_pu_shard():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5) + accept(10, M1))
    fold(st, [ts(60) + "[Notice] <Join Match> address[192.0.2.9] port[64092] party[abc] type[1] [Team_X]",
              ts(61) + "[Notice] <Update Shard Id> New Shard Id: pub_euw1b_sc_alpha_1_glow_050. Old Shard Id [Team_X]",
              ts(70) + "Loading screen for EA_JerichoStation : EA_FreeFlight closed after 13.58 seconds"])
    pub = st.public(now=BASE + 80, log_age_s=1.0)
    a = pub["arena"]
    assert (a["mode"], a["mode_name"], a["map_name"], a["match_type"], a["since"]) == \
        ("EA_FreeFlight", "Free Flight", "Jericho Station", 1, BASE + 60)
    assert a["kills"] is None and a["deaths"] == 0 and a["shard_short"] == "EUW1B · 050"
    assert pub["server"]["shard"] is None and pub["active"] == [] and pub["session"]["shards"] == 0
    assert pub["session"]["start"] == BASE + 60 and pub["session"]["game_start"] == BASE   # a match = new session
    assert "pub_euw1b_sc_alpha_1_glow_050" not in st.store.shards and "192.0.2.9" not in json.dumps(pub)
    assert pub["session"]["events"][0]["text"] == "Arena Commander: Free Flight · Jericho Station"
    fold(st, join(200))
    back = st.public(now=BASE + 210)
    assert back["arena"] is None and back["server"]["shard"] == "pub_euw1b_1_010"
    fold(st, [ts(300) + "Loading screen for Frontend_Main : SC_Frontend closed after 2.0 seconds"])
    assert st.public(now=BASE + 310)["arena"] is None


def test_new_server_connection_is_a_new_session_but_a_shard_move_is_not():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5) + accept(10, M1))
    st.on_balance(1000, BASE + 20)
    st.on_balance(5000, BASE + 30)
    fold(st, [ts(40) + "[Notice] <Update Shard Id> New Shard Id: pub_euw1b_1_020. Old Shard Id [Team_X]"])
    ses = st.public(now=BASE + 50, log_age_s=1.0)["session"]
    assert ses["start"] == BASE + 5 and ses["wallet"]["net"] == 4000 and ses["shards"] == 2
    fold(st, [ts(60) + "Loading screen for Frontend_Main : SC_Frontend closed after 2.0 seconds"] + join(100))
    ses = st.public(now=BASE + 110, log_age_s=1.0)["session"]
    assert ses["start"] == BASE + 100 and ses["game_start"] == BASE
    assert ses["wallet"]["net"] is None and ses["missions"]["accepted"] == 0 and ses["shards"] == 1
    assert [e["kind"] for e in ses["events"]] == ["join"]


def test_stats_db_records_stays_sessions_and_drops(tmp_path):
    st = fold(ms.MissionsState(ms.Store(tmp_path)), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(100))
    fold(st, [ts(700) + "[Notice] <Update Shard Id> New Shard Id: pub_euw1b_1_020. Old Shard Id [Team_X]",
              ts(4000) + '<Channel Disconnected> cause=30000 reason="Network error" x gamerules="SC_Default" '
                         'uptime_secs=40.0'] + join(4100))
    fold(st, [ts(4700) + "[Notice] something else"])
    st.finish()
    db = st.store.db
    rows = db._q('SELECT shard, start, "end", end_reason, open FROM stays ORDER BY start')
    assert [(r["shard"], r["end"] - r["start"], r["end_reason"], r["open"]) for r in rows] == [
        ("pub_euw1b_1_010", 600, "hop", 0), ("pub_euw1b_1_020", 3300, "dropped 30000", 0),
        ("pub_euw1b_1_010", 600, None, 1)]
    ses = db._q("SELECT kind, start, left, end_reason, disconnects, open FROM sessions ORDER BY start")
    assert [(r["kind"], r["end_reason"], r["open"]) for r in ses] == [
        ("menu", None, 0), ("pu", "dropped 30000", 0), ("pu", None, 1)]
    out = db.stats(now=BASE + 5000)
    assert out["totals"]["pu_s"] == 4500 and out["totals"]["disconnects"] == 1 and out["totals"]["shards"] == 2
    assert out["regions"][0]["time_s"] == 4500 and out["disconnect_codes"][0]["cause"] == "30000"
    # a replay of the same log writes the same rows
    st2 = fold(ms.MissionsState(ms.Store(tmp_path)), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(100))
    st2.finish()
    assert len(db._q("SELECT 1 FROM stays")) == 3
    blob = json.dumps(out)
    assert "192." not in blob and "pub_euw1b_1_010" not in blob          # shard ids stay in the database


def test_shard_instance_fingerprint_detects_a_replaced_shard(tmp_path):
    node = "[Notice] <ContextEstablisher Remote Change State Success> x node_id={} playerGEID=1 sessionId=2"
    a, b = "9a4024dc-e6f2-bb49-26c5-e3871ba28b86", "1b4024dc-e6f2-bb49-26c5-e3871ba28b86"
    leave = '<Channel Disconnected> cause=30016 reason="Remote Disconnect - Player requested disconnect" x ' \
            'gamerules="SC_Default" uptime_secs=40.0'
    st = fold(ms.MissionsState(ms.Store(tmp_path)), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(10))
    fold(st, [ts(11) + node.format(a)])
    assert st.public(now=BASE + 20)["server"]["instance"] == {
        "replaced": None, "last_seen_before": None, "first_seen": BASE + 10, "visits": 1}
    fold(st, [ts(50) + "[Notice] <RequestLocationInventory> Player[Somebody] requested inventory for Location[GrimHEX] [T]",
              ts(100) + leave] + join(200) + [ts(201) + node.format(a)])
    same = st.public(now=BASE + 210)["server"]
    assert same["instance"]["replaced"] is False and same["instance"]["visits"] == 2 and same["place"] is None
    fold(st, [ts(300) + leave, ts(399) + node.format(b)] + join(400))     # node line just before the join
    inst = st.public(now=BASE + 410)["server"]["instance"]
    assert inst["replaced"] is True and inst["visits"] == 1 and inst["last_seen_before"] == BASE + 300
    st.finish()
    out = st.store.db.stats(now=BASE + 500)
    assert out["replacements"]["replaced"] == 1 and out["replacements"]["returns_checked"] == 2
    assert out["replacements"]["instances"] == 2 and out["places"][0]["place"] == "GrimHEX"
    assert out["builds"] == [] and ms.statsdb.shard_build("pub_use1b_13165946_460") == "13165946"
    blob = json.dumps(out) + json.dumps(st.public(now=BASE + 410))
    assert a not in blob and b not in blob and "Somebody" not in blob      # raw node ids and names never leave


def test_ship_use_and_seat_time(tmp_path):
    st = fold(ms.MissionsState(ms.Store(tmp_path)), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(10))
    fold(st, [ts(50) + "[Notice] <Vehicle Control Flow> CVehicleMovementBase::ClearDriver: Local client node [1] "
              "releasing control token for 'ORIG_m80_974327217115' [974327217115] [Team_CGP4][Vehicle]"])
    frame = {"actor": {"state": {"seat_name": "Orig_m80_Seat_Pilot_974327217999", "crew_role": "ACTOR_CREW_ROLE_PILOT",
                                 "locomotion": "ACTOR_LOCOMOTION_STATE_SEATED"}}}
    assert ms.seat_label(frame, "ORIG_m80") == "Pilot" and ms.seat_label({}, "X") is None
    st._ship_flush_t = 1e12                                 # no heartbeat during the samples
    for i in range(4):
        st.on_ship("ORIG_m80", "pilot", 1000.0 + i, "Pilot")
    st._ship_flush_t = 0
    st.on_ship(None, None, 1004.0)
    out = st.store.db.stats(now=BASE + 100)
    assert out["ships"] == [{"class": "ORIG_m80", "flights": 1, "last_flown": BASE + 50, "time_s": 4,
                             "pilot_s": 4, "gunner_s": None, "crew_s": None}]
    assert out["seats"] == [{"class": "ORIG_m80", "seat": "Pilot", "role": "pilot", "time_s": 4}]
    assert "974327217115" not in json.dumps(out)


def test_profile_passphrase_is_read_from_the_game_profile(tmp_path):
    from sctelemetry import server
    d = tmp_path / "PTU" / "user" / "client" / "0" / "Profiles" / "default"
    d.mkdir(parents=True)
    (d / "attributes.xml").write_text('<Attributes>\n <Attr name="GameTelemetryEnabled" value="1"/>\n'
                                      ' <Attr name="GameTelemetryPassphrase" value="pilot-vanguard-missile"/>\n</Attributes>')
    assert server.profile_passphrase(tmp_path, "PTU") == "pilot-vanguard-missile"
    assert server.profile_passphrase(tmp_path, "LIVE") is None and server.profile_passphrase(None, "PTU") is None
    (tmp_path / "LIVE").mkdir()
    (tmp_path / "LIVE" / "USER.cfg").write_text("r_width = 1\n; server.game.telemetry.passphrase = no\n"
                                                "server.game.telemetry.passphrase = amber-delta-onyx\n")
    assert server.profile_passphrase(tmp_path, "LIVE") == "amber-delta-onyx"


def test_arena_map_name_drops_the_mode_suffix():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026",
                                   ts(9) + "[Notice] <Join Match> address[192.0.2.9] port[1] party[a] type[1] [T]",
                                   ts(10) + "Loading screen for EA_JerichoStation_FreeFlight : EA_FreeFlight closed after 2.39 seconds"])
    a = st.public(now=BASE + 20, log_age_s=1.0)
    assert a["arena"]["map_name"] == "Jericho Station" and a["arena"]["map"] == "EA_JerichoStation_FreeFlight"
    assert a["session"]["events"][0]["text"] == "Arena Commander: Free Flight · Jericho Station"


def test_game_closed_from_a_server_ends_the_visit_at_the_last_log_line(tmp_path):
    st = fold(ms.MissionsState(ms.Store(tmp_path)),
              [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(100) + accept(110, M1))
    fold(st, [ts(700) + "[Notice] something else"])                      # the log just stops here
    up = st.public(now=BASE + 2000, log_age_s=1300.0, game_up=True)      # quiet log, game alive: still there
    assert up["server"]["shard"] and up["session"]["running"] and len(up["active"]) == 1
    pub = st.public(now=BASE + 9000, log_age_s=8300.0, game_up=False)
    assert pub["server"]["shard"] is None and pub["server"]["since"] is None and pub["active"] == []
    assert pub["session"]["running"] is False and pub["session"]["play_s"] == 600   # joined at 100, last line at 700
    (stay,) = st.store.db._q('SELECT start, "end", end_reason, open FROM stays')
    assert (stay["end"] - BASE, stay["end_reason"], stay["open"]) == (700, "game closed", 0)
    # process not visible (Windows): the log age decides, as before
    assert ms.MissionsState.game_running(200.0) and not ms.MissionsState.game_running(400.0)
    assert ms.MissionsState.game_running(400.0, live=True) and ms.MissionsState.game_running(5.0, game_up=False)


def test_cooldown_layers_merge(tmp_path, monkeypatch):
    pk, us = tmp_path / "pk.json", tmp_path / "us.json"
    pk.write_text(json.dumps({"contracts": {"A": {"cooldown_min": 6, "latest_min": 99}, "B": {"cooldown_min": 50},
                                            "C": {"cooldown_min": 4}, "P": {"cooldown_min": 1}}}))
    us.write_text(json.dumps({"contracts": {"C": {"cooldown_min": 2}, "D": {"cooldown_min": 30}}}))
    gd = {k: {"basis": "gamedata", "cooldown_min": 3.0, "latest_min": 17.0, "limit_min": 10.0, "title": k}
          for k in "ABCD"}
    monkeypatch.setattr(ms, "COOLDOWNS_DEFAULT", pk)
    monkeypatch.setattr(ms, "COOLDOWNS_USER", us)
    monkeypatch.setattr(ms, "gamedata_cooldowns", lambda *a: (gd, "test"))
    out = ms.load_cooldowns()
    assert {k: (e["cooldown_min"], e["latest_min"], e["basis"]) for k, e in out.items()} == {
        "A": (6.0, 17.0, "gamedata"),    # seen in play raises the earliest; the dataset's latest stays
        "B": (17.0, 17.0, "gamedata"),   # never past the latest
        "C": (2.0, 17.0, "config"),      # the user's file wins outright
        "D": (30.0, 30.0, "config"), "P": (1.0, None, "config")}
    assert all(out[k]["limit_min"] == 10.0 and out[k]["title"] == k for k in "ABCD")


def test_wallet_is_sampled_after_a_new_connection():
    st = fold(ms.MissionsState(), [ts(0) + "Log started on Thu Jan  1 10:00:00 2026"] + join(5))
    st.on_balance(1000, BASE + 10)
    fold(st, [ts(90) + '<Channel Disconnected> cause=30016 reason="Remote Disconnect - Player requested '
              'disconnect" x gamerules="SC_Default" uptime_secs=40.0'] + join(100))   # new session, same bridge run
    assert st.public(now=BASE + 101)["session"]["wallet"]["net"] is None   # no sample in it yet
    st.on_balance(1000, BASE + 102)
    assert st.public(now=BASE + 103)["session"]["wallet"]["net"] == 0
    st.on_balance(1500, BASE + 110)
    w = st.public(now=BASE + 111)["session"]["wallet"]
    assert w["net"] == 500 and w["partial"] is False
