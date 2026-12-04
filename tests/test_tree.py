import json

import pytest

from wb.cloud_agent import tree

CONFIG = json.dumps(
    {
        "ports": [
            {
                "path": "/dev/ttyRS485-1",
                "baud_rate": 115200,
                "parity": "N",
                "data_bits": 8,
                "stop_bits": 2,
                "enabled": True,
                "devices": [
                    {"slave_id": 21, "device_type": "WB-MR6C", "id": "wb-mr6c_21"},
                    {"slave_id": 22, "device_type": "WB-MSW v.3", "id": "wb-msw-v3_22"},
                    {"slave_id": 99, "device_type": "acme-thermostat", "id": "acme_99"},
                ],
            },
            {
                "path": "/dev/ttyRS485-2",
                "baud_rate": 9600,
                "enabled": True,
                "devices": [{"slave_id": 5, "device_type": "WB-MDM3", "id": "wb-mdm3_5", "enabled": False}],
            },
            {"path": "/dev/ttyMOD1", "enabled": False, "devices": []},
            {
                "address": "10.0.0.5",
                "port": 502,
                "connected_to_mge": True,
                "devices": [
                    {"slave_id": 1, "device_type": "WB-MWAC", "id": "wb-mwac_1"},
                    {"slave_id": 2, "device_type": "WB-MAI6", "id": "wb-mai6_2"},
                ],
            },
        ]
    }
)
SEEN = {"wb-mr6c_21", "wb-msw-v3_22", "wb-mdm3_5", "wb-mwac_1", "wb-mai6_2", "wb-gpio", "wb-adc"}


def by_id(nodes):
    return {n["id"]: n for n in nodes}


def make(**kw):
    ctx = tree.Context(config_text=CONFIG, seen=set(SEEN), name="WB 8", **kw)
    nodes = tree.build_tree(ctx)
    tree.validate(nodes)
    return by_id(nodes)


def test_structure_and_props():
    n = make()
    assert n["ctl"]["parent"] is None
    assert n["port:ttyRS485-1"]["name"] == "RS-485-1" and n["port:ttyRS485-1"]["props"]["baud"] == 115200
    assert n["gw:10.0.0.5:502"]["props"]["mge"] is True and n["gw:10.0.0.5:502"]["name"] == "WB-MGE"
    assert n["dev:wb-mwac_1"]["parent"] == "gw:10.0.0.5:502"
    assert n["dev:wb-mr6c_21"]["props"]["model"] == "WB-MR6C"
    assert n["dev:wb-msw-v3_22"]["props"]["model"] == "WB-MSW"
    assert n["dev:acme_99"]["props"]["model"] == "acme-thermostat"  # unknown type is kept as it is
    assert n["dev:wb-mr6c_21"]["name"] == "WB-MR6C"


def test_all_ok_and_idle():
    n = make()
    assert n["dev:wb-mr6c_21"]["status"] == "ok"
    assert n["dev:wb-mdm3_5"]["status"] == "idle"
    assert n["port:ttyRS485-2"]["status"] == "ok"  # only idle devices: not a problem
    assert n["port:ttyMOD1"]["status"] == "idle"
    assert n["gw:10.0.0.5:502"]["status"] == "ok"
    assert n["ctl"]["status"] == "ok"


def test_device_without_mqtt_topics_is_unknown():
    ctx = tree.Context(config_text=CONFIG, seen=set())
    n = by_id(tree.build_tree(ctx))
    assert n["dev:wb-mr6c_21"]["status"] == "unknown" and n["port:ttyRS485-1"]["status"] == "unknown"
    assert n["ctl"]["status"] == "unknown"


def test_serial_and_fw_make_it_known():
    cache = {"/devices/wb-mr6c_21/controls/Serial": "4242", "/devices/wb-mr6c_21/controls/FW Version": "1.2"}
    n = by_id(tree.build_tree(tree.Context(config_text=CONFIG, cache=cache)))
    assert n["dev:wb-mr6c_21"]["status"] == "ok"
    assert (n["dev:wb-mr6c_21"]["props"]["serial"], n["dev:wb-mr6c_21"]["props"]["fw"]) == ("4242", "1.2")


def test_errors_gateway_partial_then_offline():
    n = make(errors={"wb-mwac_1": {"/devices/wb-mwac_1/meta/error": "r"}})
    assert n["dev:wb-mwac_1"]["status"] == "error" and n["dev:wb-mwac_1"]["props"]["err"] == "r"
    assert n["gw:10.0.0.5:502"]["status"] == "partial"
    assert n["ctl"]["status"] == "partial"
    n = make(errors={"wb-mwac_1": {"t": "r"}, "wb-mai6_2": {"t": "rp"}})
    assert n["gw:10.0.0.5:502"]["status"] == "offline"  # all devices behind the gateway do not answer
    assert n["ctl"]["status"] == "offline"


def test_port_all_bad_is_error_not_offline():
    errs = {d: {"t": "r"} for d in ("wb-mr6c_21", "wb-msw-v3_22", "acme_99")}
    n = make(errors=errs)
    assert n["port:ttyRS485-1"]["status"] == "error"
    assert n["ctl"]["status"] == "error"


def test_zigbee():
    devices = [
        {
            "friendly_name": "Coordinator",
            "ieee_address": "0x00",
            "type": "Coordinator",
            "interview_state": "SUCCESSFUL",
        },
        {
            "friendly_name": "lamp",
            "ieee_address": "0x01",
            "type": "Router",
            "interview_state": "SUCCESSFUL",
            "definition": {"vendor": "IKEA", "model": "E1"},
        },
        {
            "friendly_name": "sensor",
            "ieee_address": "0x02",
            "type": "EndDevice",
            "interview_state": "SUCCESSFUL",
        },
        {
            "friendly_name": "new",
            "ieee_address": "0x03",
            "type": "EndDevice",
            "interview_state": "IN_PROGRESS",
        },
        {
            "friendly_name": "noavail",
            "ieee_address": "0x04",
            "type": "EndDevice",
            "interview_state": "SUCCESSFUL",
        },
    ]
    n = make(zigbee_devices=devices, zigbee_available={"lamp": True, "sensor": False, "new": True})
    assert "zb:0x00" not in n
    assert n["zb:0x01"]["status"] == "ok" and n["zb:0x01"]["props"]["vendor"] == "IKEA"
    assert n["zb:0x02"]["status"] == "offline"
    assert n["zb:0x03"]["status"] == "partial"
    assert n["zb:0x04"]["status"] == "unknown" and "available" not in n["zb:0x04"]["props"]
    assert n["grp:zigbee"]["status"] == "partial"
    n = make(zigbee_devices=devices, zigbee_bridge_online=False)
    assert n["grp:zigbee"]["status"] == "offline"
    assert (
        n["zb:0x01"]["status"] == "offline" and n["zb:0x04"]["status"] == "offline"
    )  # devices follow the bridge


def test_zigbee_disabled_device_is_idle_and_does_not_hurt_the_group():
    devices = [
        {"friendly_name": "lamp", "ieee_address": "0x01", "type": "Router", "interview_state": "SUCCESSFUL"},
        {
            "friendly_name": "off",
            "ieee_address": "0x02",
            "type": "EndDevice",
            "interview_state": "SUCCESSFUL",
            "disabled": True,
        },
    ]
    n = make(zigbee_devices=devices, zigbee_available={"lamp": True, "off": False})
    assert n["zb:0x02"]["status"] == "idle"  # выключенное в zigbee2mqtt не считается сбоем
    assert n["grp:zigbee"]["status"] == "ok"


def test_no_zigbee_no_group():
    assert "grp:zigbee" not in make()


def test_system_devices_group():
    n = make(errors={"wb-adc": {"t": "r"}})
    assert n["grp:system"]["parent"] == "ctl"
    assert set(k for k in n if k.startswith("sys:")) == {"sys:wb-gpio", "sys:wb-adc"}
    assert n["sys:wb-adc"]["status"] == "error" and n["grp:system"]["status"] == "partial"
    assert "sys:wb-mr6c_21" not in n


def test_extra_collector_interface():
    def dali(ctx):
        return [tree.node("dali:gw1", "device", "port:ttyRS485-1", "DALI gw", "ok", model="WB-DALI")]

    nodes = tree.build_tree(tree.Context(config_text=CONFIG, seen=set(SEEN)), tree.COLLECTORS + [dali])
    assert "dali:gw1" in by_id(nodes)
    tree.validate(nodes)


def test_duplicate_ids_get_suffix():
    cfg = json.dumps(
        {
            "ports": [
                {
                    "path": "/dev/ttyRS485-1",
                    "devices": [{"id": "a", "slave_id": 1}, {"id": "a", "slave_id": 2}],
                }
            ]
        }
    )
    nodes = tree.build_tree(tree.Context(config_text=cfg))
    tree.validate(nodes)
    assert {"dev:a", "dev:a~2"} <= {n["id"] for n in nodes}


def test_hash_stable_and_sensitive():
    ctx = tree.Context(config_text=CONFIG, seen=set(SEEN))
    a = tree.build_tree(ctx)
    assert tree.tree_hash(a) == tree.tree_hash(list(reversed(a)))
    shuffled = [dict(reversed(list(n.items()))) for n in a]  # порядок ключей в узле не влияет на хеш
    assert tree.tree_hash(a) == tree.tree_hash(shuffled)
    ctx.errors = {"wb-mwac_1": {"t": "r"}}
    assert tree.tree_hash(a) != tree.tree_hash(tree.build_tree(ctx))
    msg = tree.tree_message(a)
    assert msg["v"] == tree.SCHEMA_VERSION == 2 and len(msg["h"]) == 64


def test_vanished_and_appeared():
    before = by_id(tree.build_tree(tree.Context(config_text=CONFIG, seen=set(SEEN))))
    gone = by_id(tree.build_tree(tree.Context(config_text=CONFIG, seen=SEEN - {"wb-mai6_2"})))
    assert before["dev:wb-mai6_2"]["status"] == "ok" and gone["dev:wb-mai6_2"]["status"] == "unknown"
    assert gone["gw:10.0.0.5:502"]["status"] == "ok"  # unknown is not an error
    cfg2 = CONFIG.replace('"id": "wb-mai6_2"', '"id": "wb-mai6_3"')
    assert "dev:wb-mai6_3" in by_id(tree.build_tree(tree.Context(config_text=cfg2)))


@pytest.mark.parametrize("text", ["{not json", "[]"])
def test_broken_config_raises(text):
    with pytest.raises(ValueError):
        tree.build_tree(tree.Context(config_text=text))


def test_empty_and_odd_shapes():
    assert [n["id"] for n in tree.build_tree(tree.Context())] == ["ctl"]
    odd = '{"ports":[1,{"devices":"x"},{"path":"p","devices":[3,{"slave_id":true,"device_type":null}]}]}'
    tree.validate(tree.build_tree(tree.Context(config_text=odd)))
    assert by_id(tree.build_tree(tree.Context()))["ctl"]["status"] == "unknown"


def test_limits():
    many = ",".join('{"id":"d%d","slave_id":%d,"device_type":"%s"}' % (i, i, "x" * 1000) for i in range(700))
    nodes = tree.build_tree(tree.Context(config_text='{"ports":[{"path":"p","devices":[%s]}]}' % many))
    assert len(nodes) <= tree.MAX_NODES
    tree.validate(nodes)


def test_validate_rejects():
    ok = tree.build_tree(tree.Context(config_text=CONFIG))
    for bad in (
        ok + [tree.node("x", "device", "nope", "x")],
        ok + [tree.node("y", "controller", None, "y")],
        ok + [ok[1]],
    ):
        with pytest.raises(ValueError):
            tree.validate(bad)


HWCONF = {
    "mod1": {"module": "wbe2-i-rs485-iso", "options": {}},
    "mod2": {"module": "wbe2-i-knx", "options": {}},
    "mod4": {"module": "wbe2r-r-zigbee", "options": {}},
    "extio1": {"module": "wbio-di-dr-14", "options": {"channels": 14}},
    "wbc": {"module": "wbc-4g-usb"},
}
ZB = [
    {"type": "Coordinator", "friendly_name": "Coordinator"},
    {"type": "Router", "friendly_name": "lamp", "ieee_address": "0x01", "interview_state": "SUCCESSFUL"},
]


def make_v2(**kw):
    kw.setdefault("hwconf", HWCONF)
    kw.setdefault("zigbee_devices", ZB)
    kw.setdefault("zigbee_available", {"lamp": True})
    kw.setdefault("zigbee_bridge_online", True)
    kw.setdefault("slot_titles", {"mod1": "Internal slot 1"})
    ctx = tree.Context(
        config_text=CONFIG.replace("ttyMOD1", "ttyMOD1"),
        seen=set(SEEN) | {"knx", "zigbee2mqtt"},
        name="WB 8",
        health={"mem_pct": 40, "disk_pct": 70, "temp_c": 45},
        fw="8.5.1",
        **kw
    )
    nodes = tree.build_tree(ctx)
    tree.validate(nodes)
    return by_id(nodes)


def test_v2_modules_and_children():
    n = make_v2()
    assert n["mod:mod1"]["kind"] == "module" and n["mod:mod1"]["parent"] == "ctl"
    assert (
        n["mod:mod1"]["props"]["slot_title"] == "Internal slot 1"
        and n["mod:mod2"]["props"]["slot_title"] == "mod2"
    )
    assert n["mod:extio1"]["props"]["slot_kind"] == "extio" and n["mod:extio1"]["props"]["channels"] == 14
    assert n["mod:wbc"]["props"]["slot_kind"] == "wbc" and n["mod:wbc"]["status"] == "unknown"
    assert n["port:ttyMOD1"]["parent"] == "mod:mod1"  # the port of the module is its child
    assert n["port:ttyRS485-1"]["parent"] == "ctl"
    assert n["grp:zigbee"]["parent"] == "mod:mod4" and n["zb:0x01"]["status"] == "ok"
    assert n["mod:mod4"]["status"] == "ok"
    assert n["mod:mod2"]["status"] == "ok"  # knx driver is in MQTT


def test_v2_knx_without_driver_is_unknown_and_zigbee_down_propagates():
    n = make_v2(zigbee_bridge_online=False)
    assert n["mod:mod4"]["status"] == "error" or n["mod:mod4"]["status"] == "offline"
    assert n["ctl"]["status"] in ("error", "offline")
    ctx = tree.Context(hwconf=HWCONF, seen=set())
    assert by_id(tree.build_tree(ctx))["mod:mod2"]["status"] == "unknown"


def test_v2_system_devices_go_to_the_root():
    n = make_v2()
    assert "grp:system" not in n and not any(k.startswith("sys:") for k in n)
    props = n["ctl"]["props"]
    assert (
        props["system_devices"] == "wb-adc, wb-gpio" and props["system_count"] == 2
    )  # knx and zigbee are not system
    assert (
        props["mem_pct"] == 40
        and props["disk_pct"] == 70
        and props["temp_c"] == 45
        and props["fw"] == "8.5.1"
    )


def test_v1_when_no_hwconf():
    n = make()  # hwconf None: the flat tree as before
    assert (
        "grp:system" in n and not any(v["kind"] == "module" for v in n.values()) and n["ctl"]["props"] == {}
    )


def test_v2_limits_and_junk():
    n = make_v2(
        hwconf={
            "mod1": 5,
            "mod2": {"module": ""},
            "mod3": None,
            "x" * 300: {"module": "wbe2-i-knx"},
            "mod4": {"module": "m" * 500},
        }
    )
    mods = [v for v in n.values() if v["kind"] == "module"]
    assert all(len(v["id"]) <= tree.MAX_STR and len(v["name"]) <= tree.MAX_STR for v in mods)
    assert {v["props"]["slot"][:4] for v in mods} == {"mod1", "xxxx", "mod4"}


def test_readers(tmp_path):
    (tmp_path / "hw.conf").write_text(json.dumps(HWCONF))
    assert tree.read_hwconf(str(tmp_path / "hw.conf")) == HWCONF
    assert tree.read_hwconf(str(tmp_path / "none")) is None
    (tmp_path / "bad").write_text("[1")
    assert tree.read_hwconf(str(tmp_path / "bad")) is None
    (tmp_path / "list").write_text("[1]")
    assert tree.read_hwconf(str(tmp_path / "list")) is None
    boards = tmp_path / "boards"
    boards.mkdir()
    (boards / "a.conf").write_text(json.dumps({"slots": [{"slot_id": "mod1", "name": "Internal slot 1"}, 7]}))
    (boards / "b.conf").write_text("garbage")
    assert tree.read_slot_titles(str(boards)) == {"mod1": "Internal slot 1"}
    (tmp_path / "mem").write_text("MemTotal: 1000 kB\nMemAvailable: 500 kB\n")
    (tmp_path / "t").write_text("46500\n")
    h = tree.read_health("/", str(tmp_path / "mem"), str(tmp_path / "t"))
    assert h["mem_pct"] == 50 and h["temp_c"] == 45 and 0 <= h["disk_pct"] <= 100
    assert tree.read_health("/nonexistent", str(tmp_path / "nomem"), str(tmp_path / "not")) == {}


def test_v2_unknown_module_does_not_make_the_root_unknown():
    n = make_v2()
    assert n["mod:wbc"]["status"] == "unknown" and n["ctl"]["status"] == "ok"
    only = by_id(tree.build_tree(tree.Context(hwconf={"mod3": {"module": "wbe3-r-gps"}})))
    assert only["ctl"]["status"] == "unknown"  # nothing known at all


def test_read_model(tmp_path):
    f = tmp_path / "model"
    f.write_bytes(b"Wiren Board 8.5\x00junk")
    assert tree.read_model(str(f)) == "Wiren Board 8.5"
    assert tree.read_model(str(tmp_path / "none")) == ""
    f.write_bytes(b"x" * 500)
    assert len(tree.read_model(str(f))) == 64
    ctx = tree.Context(hwconf={}, model="Wiren Board 8.5")
    assert tree.build_tree(ctx)[0]["props"]["model"] == "Wiren Board 8.5"


def test_read_fw_version(tmp_path):
    f = tmp_path / "fw"
    f.write_text("202606170925\n")
    assert tree.read_fw_version(str(f)) == "202606170925"
    assert tree.read_fw_version(str(tmp_path / "none")) == ""
    f.write_bytes(b"\xff\x00bad")
    assert tree.read_fw_version(str(f)) == ""
    f.write_text("a\nb\n")
    assert tree.read_fw_version(str(f)) == ""
    f.write_text("x" * 100)
    assert len(tree.read_fw_version(str(f))) == 36
    assert tree.build_tree(tree.Context(hwconf={}, fw="202606170925"))[0]["props"]["fw"] == "202606170925"


REAL_CONFIG = json.dumps(
    {
        "ports": [
            {
                "path": "/dev/ttyRS485-1",
                "enabled": True,
                "devices": [
                    {"slave_id": 42, "device_type": "WB-MWAC-v2 ver2"},
                    {"slave_id": 110, "device_type": "WB-MR6C v.3"},
                ],
            },
            {"path": "/dev/ttyRS485-2", "enabled": True, "devices": []},
        ]
    }
)


def write_templates(tmp_path):
    # real wb-mqtt-serial templates: file names and ``device.id`` differ from ``device_type`` (shortened fixtures)
    (tmp_path / "config-wb-mwac2_ver2.json").write_text(
        '{"device_type": "WB-MWAC-v2 ver2", "device": {"id": "wb-mwac-v2", "name": "x"}}'
    )
    (tmp_path / "config-wb-mr6cv3.json").write_text(
        '// c\n{"device_type": "WB-MR6C v.3", "device": {"id": "wb-mr6cv3"}}'
    )
    (tmp_path / "broken.json").write_text("{")
    return [str(tmp_path)]


def test_device_id_comes_from_the_template(tmp_path):
    dirs = write_templates(tmp_path)
    types = tree.config_device_types(REAL_CONFIG)
    assert types == ["WB-MWAC-v2 ver2", "WB-MR6C v.3"]
    ids = tree.read_template_ids(types, dirs)
    assert ids == {"WB-MWAC-v2 ver2": "wb-mwac-v2", "WB-MR6C v.3": "wb-mr6cv3"}
    seen = {"wb-mwac-v2_42", "wb-mr6cv3_110", "wb-gpio", "knx"}
    ctx = tree.Context(config_text=REAL_CONFIG, seen=seen, template_ids=ids, hwconf={})
    n = by_id(tree.build_tree(ctx))
    assert "dev:wb-mwac-v2_42" in n and "dev:wb-mr6cv3_110" in n
    assert (
        n["ctl"]["props"]["system_count"] == 2
    )  # wb-gpio and knx (no KNX module in hwconf): the configured devices are not system
    assert n["port:ttyRS485-2"]["status"] == "idle"  # empty port: nothing to check
    assert n["ctl"]["status"] == "ok"


def test_no_template_keeps_the_guess(tmp_path):
    assert tree.read_template_ids(["WB-MR6C v.3"], [str(tmp_path)]) == {}
    assert tree.config_device_types("not json") == []
    ctx = tree.Context(config_text=REAL_CONFIG)
    assert "dev:wb-mr6c-v.3_110" in by_id(tree.build_tree(ctx))


def test_system_names_are_cut_on_a_name_boundary():
    names = ["device-%02d" % i for i in range(30)]
    text = tree._join_names(names)  # pylint:disable=protected-access
    assert len(text) <= tree.MAX_SYSTEM_NAMES
    head, tail = text.rsplit(", ... +", 1)
    assert head.split(", ") == names[: len(head.split(", "))] and int(tail) == 30 - len(head.split(", "))
    assert tree._join_names(["a", "b"]) == "a, b"  # pylint:disable=protected-access
    assert tree._join_names(["x" * 300]) == "x" * tree.MAX_SYSTEM_NAMES  # pylint:disable=protected-access


DM_STATE = json.dumps(
    {
        "devices": [
            {
                "port": {"path": "/dev/ttyRS485-1"},
                "cfg": {"slave_id": 42},
                "sn": "232943",
                "errors": [],
                "fw": {"version": "1.21.3"},
            },
            {
                "port": {"path": "/dev/ttyRS485-1"},
                "cfg": {"slave_id": 110},
                "errors": [{"id": "x", "message": "bad crc"}],
                "fw": {"version": "1.21.4"},
            },
            {"port": "junk", "cfg": {}},
            "junk",
        ]
    }
)


def test_firmware_and_errors_from_device_manager():
    dm = tree.parse_dm_state(DM_STATE)
    assert dm == {
        ("ttyRS485-1", 42): {"fw": "1.21.3", "errors": ""},
        ("ttyRS485-1", 110): {"fw": "1.21.4", "errors": "bad crc"},
    }
    assert tree.parse_dm_state("{") == {} and tree.parse_dm_state('{"devices": 5}') == {}
    ctx = tree.Context(
        config_text=REAL_CONFIG,
        template_ids={"WB-MWAC-v2 ver2": "wb-mwac-v2", "WB-MR6C v.3": "wb-mr6cv3"},
        dm_devices=dm,
        hwconf={},
    )
    n = by_id(tree.build_tree(ctx))
    assert (
        n["dev:wb-mwac-v2_42"]["props"]["fw"] == "1.21.3"
        and "dm_errors" not in n["dev:wb-mwac-v2_42"]["props"]
    )
    assert (
        n["dev:wb-mr6cv3_110"]["props"]["fw"] == "1.21.4"
        and n["dev:wb-mr6cv3_110"]["props"]["dm_errors"] == "bad crc"
    )


def test_knx_stays_system_without_a_module_and_empty_mod_ports_are_hidden():
    config = json.dumps(
        {
            "ports": [
                {"path": "/dev/ttyMOD1", "enabled": False, "devices": []},
                {"path": "/dev/ttyMOD2", "enabled": False, "devices": []},
            ]
        }
    )
    ctx = tree.Context(
        config_text=config, seen={"knx", "wb-gpio"}, hwconf={"mod2": {"module": "wbe2-i-rs485"}}
    )
    n = by_id(tree.build_tree(ctx))
    assert "port:ttyMOD1" not in n and "port:ttyMOD2" in n  # the slot with a module keeps its port
    assert n["ctl"]["props"]["system_devices"] == "knx, wb-gpio"
    ctx = tree.Context(seen={"knx"}, hwconf={"mod2": {"module": "wbe2-knx"}})
    assert "system_devices" not in by_id(tree.build_tree(ctx))["ctl"]["props"]


def test_health_from_the_controller_topics_not_from_this_machine():
    values = {
        "ram_used": "1047",
        "ram_total": "3931",
        "root_used": "1310",
        "root_total": "1946",
        "board_temp": "39.04",
    }
    assert tree.health_from_topics(values) == {"mem_pct": 25, "disk_pct": 65, "temp_c": 40}
    assert tree.health_from_topics({"ram_used": "x", "ram_total": "0"}) == {}
    ctx = tree.Context(health=tree.health_from_topics(values), model="Wirenboard 8", hwconf={})
    props = by_id(tree.build_tree(ctx))["ctl"]["props"]
    assert (props["mem_pct"], props["disk_pct"], props["temp_c"]) == (25, 65, 40)


MGE_CONFIG = json.dumps(
    {
        "ports": [
            {
                "address": "192.168.1.40",
                "port": 503,
                "enabled": True,
                "devices": [{"device_type": "wb_mio", "slave_id": "247"}],
            }
        ]
    }
)
MGE_DM = json.dumps(
    {
        "devices": [
            {
                "port": {"path": "192.168.1.40:503"},
                "cfg": {"slave_id": 247},
                "sn": "379033",
                "errors": [],
                "fw": {"version": "1.7.0"},
            }
        ]
    }
)


def test_wb_mio_over_tcp_is_one_mge_branch_with_serial_and_firmware():
    # real controller: no connected_to_mge, serial control in lower case, dm gives the port as "host:port"
    ctx = tree.Context(
        config_text=MGE_CONFIG,
        cache={"/devices/wb_mio_247/controls/serial": "379033"},
        seen={"wb_mio_247"},
        dm_devices=tree.parse_dm_state(MGE_DM),
    )
    nodes = by_id(tree.build_tree(ctx))
    gw = nodes["gw:192.168.1.40:503"]
    assert gw["name"] == "WB-MGE" and gw["props"]["mge"] is True
    assert "dev:wb_mio_247" not in nodes  # the gateway's own device is folded into the gateway node
    assert (
        gw["props"]["serial"] == "379033" and gw["props"]["fw"] == "1.7.0" and gw["props"]["slave_id"] == 247
    )
    assert gw["props"]["device_id"] == "wb_mio_247"
    assert gw["status"] == "ok" and len([n for n in nodes.values() if n["kind"] != "controller"]) == 1


def test_mge_with_devices_behind_keeps_them_as_children():
    cfg = json.dumps(
        {
            "ports": [
                {
                    "address": "10.0.0.5",
                    "port": 502,
                    "connected_to_mge": True,
                    "devices": [
                        {"device_type": "wb_mio", "slave_id": "247"},
                        {"device_type": "wb-msw-v.3", "slave_id": "5"},
                    ],
                }
            ]
        }
    )
    nodes = by_id(tree.build_tree(tree.Context(config_text=cfg)))
    kids = [n for n in nodes.values() if n["parent"] == "gw:10.0.0.5:502"]
    assert len(kids) == 1 and kids[0]["props"]["model"] == "WB-MSW"


def test_two_tcp_ports_of_one_mge_are_one_gateway_with_two_buses():
    # real controller with a gateway: :503 holds the MGE itself, :502 holds WB-LED 210
    import os

    base = os.path.join(os.path.dirname(__file__), "..", "..", "..", "artifacts", "q6d2", "real")
    if not os.path.isdir(base):
        pytest.skip("no real data")
    with open(os.path.join(base, "wb-mqtt-serial.conf")) as f:
        cfg = f.read()
    ctx = tree.Context(
        config_text=cfg,
        cache={
            "/devices/wb_mio_247/controls/serial": "379033",
            "/devices/wb-led_210/controls/serial": "235090",
        },
        seen={"wb_mio_247", "wb-led_210"},
    )
    nodes = by_id(tree.build_tree(ctx))
    tree.validate(list(nodes.values()))
    gws = [n for n in nodes.values() if n["kind"] == "gateway"]
    assert [g["id"] for g in gws] == ["gw:192.168.1.40"] and gws[0]["name"] == "WB-MGE"
    assert gws[0]["props"]["serial"] == "379033" and "port" not in gws[0]["props"]
    b1, b2 = nodes["bus:192.168.1.40:502"], nodes["bus:192.168.1.40:503"]
    assert (b1["name"], b1["parent"]) == ("WB-MGE · RS-485 1 (:502)", "gw:192.168.1.40")
    assert (b2["name"], b2["status"]) == ("WB-MGE · RS-485 2 (:503)", "idle")
    assert nodes["dev:wb-led_210"]["parent"] == b1["id"] and nodes["dev:wb-led_210"]["status"] == "ok"
    assert gws[0]["status"] == "ok"


def test_two_tcp_ports_without_mge_stay_two_network_gateways():
    cfg = json.dumps(
        {
            "ports": [
                {
                    "address": "10.0.0.9",
                    "port": 502,
                    "devices": [{"device_type": "wb-msw-v.3", "slave_id": "1"}],
                },
                {
                    "address": "10.0.0.9",
                    "port": 503,
                    "devices": [{"device_type": "wb-msw-v.3", "slave_id": "2"}],
                },
            ]
        }
    )
    nodes = tree.build_tree(tree.Context(config_text=cfg))
    assert sorted(n["id"] for n in nodes if n["kind"] == "gateway") == ["gw:10.0.0.9:502", "gw:10.0.0.9:503"]
    assert not [n for n in nodes if n["id"].startswith("bus:")]


def test_health_does_not_flap_on_a_bucket_edge():
    base = {"ram_total": "1000", "ram_used": "400", "board_temp": "42.0"}
    first = tree.health_from_topics(base)
    assert first["temp_c"] == 40
    # 42.6 rounds to 45 on its own, but is within the hysteresis of the current bucket
    edge = tree.health_from_topics({**base, "board_temp": "42.6"}, first)
    assert edge["temp_c"] == 40
    assert tree.health_from_topics({**base, "board_temp": "42.4"}, edge)["temp_c"] == 40
    # a real move leaves the bucket
    assert tree.health_from_topics({**base, "board_temp": "43.6"}, edge)["temp_c"] == 45
    assert tree.health_from_topics({**base, "board_temp": "36.0"}, edge)["temp_c"] == 35


# --- Q6h: "does not answer" / "works with errors" / bus warning ---
RS1 = ("wb-mr6c_21", "wb-msw-v3_22", "acme_99")


def ctl_err(did, name, letters):
    return {"/devices/%s/controls/%s/meta/error" % (did, name): letters}


def three_controls(did="wb-mr6c_21"):
    return {did: {"K1", "K2", "K3"}}


def test_all_channels_read_error_is_not_answering():
    errs = {
        "wb-mr6c_21": {
            **ctl_err("wb-mr6c_21", "K1", "r"),
            **ctl_err("wb-mr6c_21", "K2", "r"),
            **ctl_err("wb-mr6c_21", "K3", "r"),
        }
    }
    n = make(errors=errs, controls=three_controls())
    assert n["dev:wb-mr6c_21"]["status"] == "error" and n["dev:wb-mr6c_21"]["props"]["err"] == "r"


def test_some_channels_read_error_is_with_errors():
    errs = {"wb-mr6c_21": ctl_err("wb-mr6c_21", "K1", "r")}
    n = make(errors=errs, controls=three_controls())
    assert n["dev:wb-mr6c_21"]["status"] == "partial" and n["dev:wb-mr6c_21"]["props"]["err"] == "r"
    assert n["port:ttyRS485-1"]["status"] == "partial"


def test_write_error_is_with_errors_even_without_read_error():
    n = make(errors={"wb-mr6c_21": ctl_err("wb-mr6c_21", "K1", "w")}, controls=three_controls())
    assert n["dev:wb-mr6c_21"]["status"] == "partial" and n["dev:wb-mr6c_21"]["props"]["err"] == "w"


def test_poll_period_is_a_bus_warning_not_a_device_error():
    errs = {d: ctl_err(d, "K1", "p") for d in ("wb-mr6c_21", "wb-msw-v3_22")}
    n = make(errors=errs, controls=three_controls())
    assert n["dev:wb-mr6c_21"]["status"] == "ok" and "err" not in n["dev:wb-mr6c_21"]["props"]
    assert n["port:ttyRS485-1"]["props"]["late"] == 2
    assert n["port:ttyRS485-1"]["status"] == "ok" and n["ctl"]["status"] in ("ok", "partial", "unknown")
    assert "late" not in n["port:ttyRS485-2"]["props"]


def test_unknown_channels_with_read_error_do_not_look_alive():
    n = make(
        errors={"wb-mr6c_21": ctl_err("wb-mr6c_21", "K1", "r")}
    )  # no channel list: no successful read is known
    assert n["dev:wb-mr6c_21"]["status"] == "error"


def test_disabled_device_with_errors_stays_idle():
    n = make(errors={"wb-mdm3_5": {"t": "r"}})
    assert n["dev:wb-mdm3_5"]["status"] == "idle"


def test_mixed_r_and_w_on_other_channels_is_not_answering_when_all_r():
    errs = {
        "wb-mr6c_21": {
            **ctl_err("wb-mr6c_21", "K1", "rw"),
            **ctl_err("wb-mr6c_21", "K2", "r"),
            **ctl_err("wb-mr6c_21", "K3", "r"),
        }
    }
    n = make(errors=errs, controls=three_controls())
    assert n["dev:wb-mr6c_21"]["status"] == "error" and n["dev:wb-mr6c_21"]["props"]["err"] == "rw"
