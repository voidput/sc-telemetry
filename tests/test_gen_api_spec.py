"""scripts/gen_api_spec.py: observed column for fields inside repeated messages, and redaction of private
values. Invented mini schema + recording only (fake ids, fake handle), never real recording content."""
import importlib.util
import json
import pathlib

from google.protobuf import descriptor_pb2 as dpb

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("gen_api_spec", ROOT / "scripts" / "gen_api_spec.py")
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)  # main() only runs as a script

P = f".{gen.PKG}."
REP, OPT = 3, 1  # FieldDescriptorProto labels


def fld(name, num, typ, label=OPT, type_name=None):
    f = dpb.FieldDescriptorProto(name=name, number=num, type=typ, label=label)
    if type_name:
        f.type_name = P + type_name
    return f


def msg(name, *fields):
    return P + name, dpb.DescriptorProto(name=name, field=list(fields))


MSGS = dict([
    msg("TelemetryStreamResponse", fld("weapons", 4, 11, type_name="WeaponsFrame"),
        fld("actor", 5, 11, type_name="ActorFrame"), fld("vehicle", 3, 11, type_name="VehicleFrame"),
        fld("header", 1, 11, type_name="FrameHeader")),
    msg("WeaponsFrame", fld("weapons", 1, 11, REP, "WeaponState"), fld("countermeasures", 2, 11, REP, "Countermeasures")),
    msg("WeaponState", fld("name", 1, 9), fld("is_powered", 2, 8)),
    msg("Countermeasures", fld("amount", 2, 13)),
    msg("ActorFrame", fld("location", 1, 11, type_name="ActorLocation"), fld("player_name", 9, 9)),
    msg("ActorLocation", fld("hierarchy", 1, 11, REP, "LocationName"), fld("jurisdiction", 2, 11, type_name="LocationName")),
    msg("LocationName", fld("id", 1, 9), fld("display_name", 2, 9)),
    msg("VehicleFrame", fld("state", 1, 11, type_name="VehicleState")),
    msg("VehicleState", fld("name", 1, 9), fld("class_name", 2, 9)),
    msg("FrameHeader", fld("sequence", 1, 4), fld("game_time_unix_ms", 2, 3)),
])

FRAME = {
    "header": {"sequence": "42", "game_time_unix_ms": "1700000123456"},
    "weapons": {"weapons": [{"name": "TEST_Gun_S1_000012345678", "is_powered": True},
                            {"name": "TEST_Gun_S1_00001234", "is_powered": False}],
                "countermeasures": [{"amount": 48}, {"amount": 20}]},
    "actor": {"player_name": "Invented_Handle", "location": {"hierarchy": [
        {"id": "TestSystem", "display_name": "Test System"}, {"id": "TestMoon", "display_name": "Test Moon"}]}},
    "vehicle": {"state": {"name": "X01 Custom Ship Name", "class_name": "TEST_Ship"}},
}


def observed(tmp_path, msg_name, field):
    rec = tmp_path / "rec.jsonl"
    rec.write_text("".join(json.dumps({"t": 100.0 + i, "frame": FRAME}) + "\n" for i in range(3)), encoding="utf-8")
    obs = gen.observe(rec)
    where = gen.paths_by_message(MSGS, P + "TelemetryStreamResponse")
    f = next(x for x in MSGS[P + msg_name].field if x.name == field)
    return gen.observed_cell(obs, where[P + msg_name], f), where


def test_repeated_message_paths_carry_brackets(tmp_path):
    _, where = observed(tmp_path, "WeaponState", "name")
    assert where[P + "WeaponState"] == ["weapons.weapons[]"]
    assert where[P + "LocationName"] == ["actor.location.hierarchy[]", "actor.location.jurisdiction"]


def test_scalars_inside_repeated_messages_are_observed(tmp_path):
    assert observed(tmp_path, "Countermeasures", "amount")[0] == "20 … 48"
    assert observed(tmp_path, "WeaponState", "is_powered")[0] == "`True`, `False`"
    loc = observed(tmp_path, "LocationName", "display_name")[0]  # jurisdiction path has no data
    assert "Test Moon" in loc and "not seen" not in loc
    assert observed(tmp_path, "WeaponsFrame", "weapons")[0] == "len 2"


def test_private_values_never_reach_the_doc(tmp_path):
    names = observed(tmp_path, "WeaponState", "name")[0]
    assert "12345678" not in names and "00001234" not in names  # 12- and 8-digit entity ids masked
    assert "_000000000001" in names
    assert observed(tmp_path, "ActorFrame", "player_name")[0] == "`<redacted>`"
    assert observed(tmp_path, "VehicleState", "name")[0] == "`<redacted>`"
    assert observed(tmp_path, "FrameHeader", "game_time_unix_ms")[0] == "`<redacted>`"
    assert observed(tmp_path, "VehicleState", "class_name")[0] == "`TEST_Ship`"
