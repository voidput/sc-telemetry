"""StarOrg Codex export -> mission details (codex.py). Invented export rows only."""
import json

from sctelemetry import codex


def _gd(schema=9, **contract):
    base = {"debugName": "Bounty_Test_01", "id": "c1"}
    base.update(contract)
    return {"schema": schema, "contracts": [base], "blueprints": [], "blueprintPools": [],
            "reputationStandings": [{"name": "ReputationStanding_Test_Rank2", "minReputation": 800.0}]}


def _codex(gd):
    c = codex.Codex("PTU", binary="x")
    c.index(gd)
    return c


def test_details_from_export():
    c = _codex(_gd(cooldown={"minutes": 45.0, "variation": 5.0}, respawn={"minutes": 5.0},
                   crimeStat={"min": 0.0, "max": 2.0}, minStanding="ReputationStanding_Test_Rank2",
                   reputation=[{"faction": "factionreputation_test_small", "amount": 10.0, "onSuccess": True},
                               {"faction": "x.FactionReputation_Test_Big", "amount": 400.0, "onSuccess": True},
                               {"faction": "factionreputation_test_fail", "amount": -50.0, "onSuccess": False, "onFailure": True}],
                   onceOnly=True, systems=["Stanton"], itemRewards=[{"item": "a"}, {"item": "b"}]))
    d = c.details_for("bounty_test_01")  # Game.log casing differs from the export
    assert d == {
        "cooldown_min": {"min": 40.0, "max": 50.0}, "respawn_min": {"min": 5.0, "max": 5.0},
        "crime_stat": {"min": 0.0, "max": 2.0},
        "min_standing": {"name": "ReputationStanding_Test_Rank2", "min_reputation": 800.0},
        "reputation": [{"faction": "factionreputation_test_big", "amount": 400.0},
                       {"faction": "factionreputation_test_small", "amount": 10.0}],
        "once_only": True, "systems": ["Stanton"], "item_rewards": 2,
    }
    assert c.status()["contracts_with_details"] == 1 and c.status()["schema"] == 9


def test_no_details_when_export_has_none_or_is_old_or_malformed():
    assert _codex(_gd()).details_for("Bounty_Test_01") is None
    assert _codex(_gd(schema=8, cooldown={"minutes": 45.0})).details_for("Bounty_Test_01") is None
    bad = _codex(_gd(cooldown={"minutes": "soon"}, respawn=7, crimeStat="high", minStanding=3,
                     reputation=["x", {"amount": True, "onSuccess": True}], systems=[1, ""], itemRewards=[]))
    assert bad.details_for("Bounty_Test_01") is None
    assert _codex(_gd(minStanding="Unknown_Rank")).details_for("Bounty_Test_01") == {
        "min_standing": {"name": "Unknown_Rank", "min_reputation": None}}
    assert _codex({"schema": 9}).details_for("anything") is None and _codex(_gd()).details_for(None) is None


def test_two_generators_first_value_wins_and_fields_merge():
    gd = _gd(cooldown={"minutes": 30.0})
    gd["contracts"].append({"debugName": "BOUNTY_TEST_01", "cooldown": {"minutes": 60.0}, "onceOnly": True})
    assert _codex(gd).details_for("Bounty_Test_01") == {"cooldown_min": {"min": 30.0, "max": 30.0}, "once_only": True}


def test_annotate_adds_details_to_active_and_cooldown_rows_only_when_known():
    c = _codex(_gd(cooldown={"minutes": 15.0}))
    out = c.annotate({"available": True, "active": [{"contract": "Bounty_Test_01"}, {"contract": "Other"}],
                      "cooldowns": [{"contract": "bounty_test_01"}], "blueprints": {}})
    assert out["active"][0]["details"] == {"cooldown_min": {"min": 15.0, "max": 15.0}}
    assert "details" not in out["active"][1] and "rewards" not in out["active"][0]
    assert out["cooldowns"][0]["details"]["cooldown_min"]["min"] == 15.0
    out["active"][0]["details"]["cooldown_min"]["min"] = 1  # rows get a copy: the index is not handed out
    assert c.details_for("Bounty_Test_01")["cooldown_min"]["min"] == 15.0


def test_cooldown_entries_fill_only_missing_contract_timers():
    from sctelemetry import missions, server
    gd = _gd(cooldown={"minutes": 60.0, "variation": 5.0}, respawn={"minutes": 5.0, "variation": 2.0})
    gd["contracts"] += [{"debugName": "Once_Test", "onceOnly": True}, {"debugName": "Plain_Test", "crimeStat": {"min": 0.0, "max": 1.0}},
                        {"debugName": "Have_Test", "cooldown": {"minutes": 10.0}}, {"debugName": "Seen_Test", "cooldown": {"minutes": 5.0, "variation": 5.0}}]
    c = _codex(gd)
    ent = c.cooldown_entries()
    assert ent["Bounty_Test_01"] == {"basis": "codex", "cooldown_min": 58.0, "latest_min": 72.0, "once_only": False}
    assert ent["Once_Test"]["once_only"] is True and "Plain_Test" not in ent
    st = missions.MissionsState(cooldowns={
        "Have_Test": {"basis": "gamedata", "cooldown_min": 1.0, "latest_min": 2.0},
        "Seen_Test": {"basis": "config", "cooldown_min": 6.0, "latest_min": None}})
    assert server.codex_fill_cooldowns(st, c) == 3
    assert st.cooldowns["Bounty_Test_01"]["basis"] == "codex"
    assert st.cooldowns["Have_Test"] == {"basis": "gamedata", "cooldown_min": 1.0, "latest_min": 2.0}  # dataset wins
    assert st.cooldowns["Seen_Test"]["cooldown_min"] == 6.0 and st.cooldowns["Seen_Test"]["latest_min"] == 10.0  # seen-in-play raises earliest
    assert server.codex_fill_cooldowns(None, c) == 0 and server.codex_fill_cooldowns(st, c) == 0


def _rifles():
    """A contract paying three blueprints; the export names them by key only."""
    bps = [{"recordName": f"CraftingBlueprintRecord.BP_CRAFT_rifle{s}", "id": f"id{s}",
            "produces": f"rifle{s}", "producesNameKey": f"@item_Namerifle{s}"} for s in ("", "_a", "_b")]
    return {"schema": 9, "reputationStandings": [], "blueprints": bps,
            "blueprintPools": [{"name": "Pool", "blueprints": [{"blueprint": b["recordName"].split(".")[-1]} for b in bps]}],
            "contracts": [{"debugName": "Job", "blueprintRewards": [{"pool": "Pool", "chance": 1.0}]}]}


def test_blueprints_known_by_name_only_count_as_owned(tmp_path):
    ini = tmp_path / "LIVE" / "Data" / "Localization" / "english" / "global.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text('﻿item_Namerifle=K2 Rifle\nitem_Namerifle_a,P=K2 "Camo" Rifle\n'
                   'item_Namerifle_b=K2 Battery\nitem_Namerifle_short=K2\n', encoding="utf-8")
    owned = {"entries": [{"entry": {"name": 'K2 "Camo" Rifle', "sources": [{"kind": "log"}]}},
                         {"entry": {"name": "Other", "ids": ["zz"]}}]}
    run = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": json.dumps(owned).encode()})()
    c = codex.Codex("LIVE", sc_dir=tmp_path, binary="x", run=run)
    c.index(_rifles())
    c.load_names()
    assert c.rewards("job") == {"total": 3, "owned": 0, "missing": ["K2 Rifle", 'K2 "Camo" Rifle', "K2 Battery"]}
    c.load_owned()                                   # the log entry has a name and no id
    assert c.rewards("job")["owned"] == 1 and 'K2 "Camo" Rifle' not in c.rewards("job")["missing"]
    c.names_source = lambda: ["[H] K2 Battery", None]   # a toast the bridge saw: tag and plain space
    assert c.rewards("job") == {"total": 3, "owned": 2, "missing": ["K2 Rifle"]}
    c.names_source = lambda: 1 / 0                    # a broken source never breaks the lookup
    assert c.rewards("job")["owned"] == 1


def test_without_the_game_text_name_only_blueprints_stay_missing(tmp_path):
    c = codex.Codex("LIVE", sc_dir=tmp_path, binary="x")
    c.index(_rifles())
    c.load_names()
    c.owned_names = {"k2 rifle"}
    assert c.rewards("job") == {"total": 3, "owned": 0, "missing": ["rifle", "rifle a", "rifle b"]}
    assert codex.norm_name(" [E-S3]  M5A Cannon ") == "m5a cannon"
