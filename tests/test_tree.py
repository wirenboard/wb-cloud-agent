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


def test_structure_props_and_statuses():
    n = make()
    assert n["ctl"]["parent"] is None and n["ctl"]["status"] == "ok"
    assert n["port:ttyRS485-1"]["name"] == "RS-485-1" and n["port:ttyRS485-1"]["props"]["baud"] == 115200
    assert n["gw:10.0.0.5:502"]["props"]["mge"] is True and n["gw:10.0.0.5:502"]["name"] == "WB-MGE"
    assert n["dev:wb-mwac_1"]["parent"] == "gw:10.0.0.5:502"
    assert n["dev:wb-msw-v3_22"]["props"]["model"] == "WB-MSW"
    assert n["dev:acme_99"]["props"]["model"] == "acme-thermostat"  # unknown type is kept as it is
    assert n["dev:wb-mr6c_21"]["status"] == "ok" and n["dev:wb-mdm3_5"]["status"] == "idle"
    assert n["port:ttyRS485-2"]["status"] == "ok"  # only idle devices: not a problem
    assert n["port:ttyMOD1"]["status"] == "idle" and n["gw:10.0.0.5:502"]["status"] == "ok"
    assert "grp:zigbee" not in n and not any(v["kind"] == "module" for v in n.values())


def test_device_without_mqtt_topics_is_unknown_until_serial_or_fw_shows_up():
    n = by_id(tree.build_tree(tree.Context(config_text=CONFIG, seen=set())))
    assert n["dev:wb-mr6c_21"]["status"] == n["port:ttyRS485-1"]["status"] == n["ctl"]["status"] == "unknown"
    cache = {"/devices/wb-mr6c_21/controls/Serial": "4242", "/devices/wb-mr6c_21/controls/FW Version": "1.2"}
    n = by_id(tree.build_tree(tree.Context(config_text=CONFIG, cache=cache)))
    assert n["dev:wb-mr6c_21"]["status"] == "ok"
    assert (n["dev:wb-mr6c_21"]["props"]["serial"], n["dev:wb-mr6c_21"]["props"]["fw"]) == ("4242", "1.2")


def test_errors_gateway_partial_then_offline():
    n = make(errors={"wb-mwac_1": {"/devices/wb-mwac_1/meta/error": "r"}})
    assert n["dev:wb-mwac_1"]["status"] == "error" and n["dev:wb-mwac_1"]["props"]["err"] == "r"
    assert n["gw:10.0.0.5:502"]["status"] == n["ctl"]["status"] == "partial"
    n = make(errors={"wb-mwac_1": {"t": "r"}, "wb-mai6_2": {"t": "rp"}})
    assert n["gw:10.0.0.5:502"]["status"] == "offline"  # nothing behind it answers
    assert n["ctl"]["status"] == "error"  # but the controller itself does: never "offline"
    n = make(errors={d: {"t": "r"} for d in ("wb-mr6c_21", "wb-msw-v3_22", "acme_99")})
    assert n["port:ttyRS485-1"]["status"] == n["ctl"]["status"] == "error"  # a serial port is not "offline"


def zb(name, ieee, kind="EndDevice", state="SUCCESSFUL", **kw):
    return {"friendly_name": name, "ieee_address": ieee, "type": kind, "interview_state": state, **kw}


def test_zigbee():
    devices = [
        zb("Coordinator", "0x00", "Coordinator"),
        zb("lamp", "0x01", "Router", definition={"vendor": "IKEA", "model": "E1"}),
        zb("sensor", "0x02"),
        zb("new", "0x03", state="IN_PROGRESS"),
        zb("noavail", "0x04"),
        zb("off", "0x05", disabled=True),
    ]
    n = make(
        zigbee_devices=devices, zigbee_available={"lamp": True, "sensor": False, "new": True, "off": False}
    )
    assert "zb:0x00" not in n
    assert n["zb:0x01"]["status"] == "ok" and n["zb:0x01"]["props"]["vendor"] == "IKEA"
    assert n["zb:0x02"]["status"] == "offline" and n["zb:0x03"]["status"] == "partial"
    assert n["zb:0x04"]["status"] == "unknown" and "available" not in n["zb:0x04"]["props"]
    assert n["zb:0x05"]["status"] == "idle"  # switched off in zigbee2mqtt: not a failure
    assert n["grp:zigbee"]["status"] == "partial"
    n = make(zigbee_devices=devices, zigbee_bridge_online=False)
    assert n["grp:zigbee"]["status"] == "offline"
    assert n["zb:0x01"]["status"] == n["zb:0x04"]["status"] == "offline"  # devices follow the bridge
    n = make(zigbee_devices=devices[:2] + devices[5:], zigbee_available={"lamp": True})
    assert n["grp:zigbee"]["status"] == "ok"  # a disabled device does not hurt the group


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


def test_vanished_device_is_unknown_not_an_error():
    gone = by_id(tree.build_tree(tree.Context(config_text=CONFIG, seen=SEEN - {"wb-mai6_2"})))
    assert gone["dev:wb-mai6_2"]["status"] == "unknown" and gone["gw:10.0.0.5:502"]["status"] == "ok"


@pytest.mark.parametrize("text", ["{not json", "[]"])
def test_broken_config_is_an_error_of_the_root_not_an_exception(text):
    nodes = tree.build_tree(tree.Context(config_text=text))
    tree.validate(nodes)
    assert [(n["id"], n["status"]) for n in nodes] == [("ctl", "error")]
    assert "bad wb-mqtt-serial config" in nodes[0]["props"]["config_error"]


def test_odd_shapes_and_limits():
    assert by_id(tree.build_tree(tree.Context()))["ctl"]["status"] == "unknown"
    odd = '{"ports":[1,{"devices":"x"},{"path":"p","devices":[3,{"slave_id":true,"device_type":null}]}]}'
    tree.validate(tree.build_tree(tree.Context(config_text=odd)))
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
        config_text=CONFIG, seen=set(SEEN) | {"knx", "zigbee2mqtt"}, name="WB 8", fw="8.5.1", **kw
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
    assert n["port:ttyMOD1"]["parent"] == "mod:mod1"  # the port of the module is its child
    assert n["port:ttyRS485-1"]["parent"] == "ctl" and n["ctl"]["props"]["fw"] == "8.5.1"
    assert n["grp:zigbee"]["parent"] == "mod:mod4" and n["zb:0x01"]["status"] == "ok"
    assert n["mod:mod4"]["status"] == n["mod:mod2"]["status"] == "ok"  # knx driver is in MQTT
    # a module nobody can check does not make the root unknown, unless nothing is known at all
    assert n["mod:wbc"]["props"]["slot_kind"] == "wbc" and n["mod:wbc"]["status"] == "unknown"
    assert n["ctl"]["status"] == "ok"
    only = by_id(tree.build_tree(tree.Context(hwconf={"mod3": {"module": "wbe3-r-gps"}})))
    assert only["ctl"]["status"] == "unknown"


def test_v2_knx_without_driver_is_unknown_and_zigbee_down_propagates():
    n = make_v2(zigbee_bridge_online=False)
    assert n["mod:mod4"]["status"] in ("error", "offline") and n["ctl"]["status"] in ("error", "offline")
    ctx = tree.Context(hwconf=HWCONF, seen=set())
    assert by_id(tree.build_tree(ctx))["mod:mod2"]["status"] == "unknown"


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


def test_readers_of_files(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"Wiren Board 8.5\x00junk")
    assert tree.read_model(str(f)) == "Wiren Board 8.5" and tree.read_model(str(tmp_path / "none")) == ""
    f.write_bytes(b"x" * 500)
    assert len(tree.read_model(str(f))) == 64
    f.write_text("202606170925\n")
    assert (
        tree.read_fw_version(str(f)) == "202606170925" and tree.read_fw_version(str(tmp_path / "none")) == ""
    )
    for bad in (b"\xff\x00bad", b"a\nb\n"):
        f.write_bytes(bad)
        assert tree.read_fw_version(str(f)) == ""
    f.write_text("x" * 100)
    assert len(tree.read_fw_version(str(f))) == 36
    ctx = tree.Context(hwconf={}, model="Wiren Board 8.5", fw="202606170925")
    assert tree.build_tree(ctx)[0]["props"] == {"model": "Wiren Board 8.5", "fw": "202606170925"}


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
    assert n["port:ttyRS485-2"]["status"] == "idle"  # empty port: nothing to check
    assert n["ctl"]["status"] == "ok"


def test_no_template_keeps_the_guess(tmp_path):
    assert tree.read_template_ids(["WB-MR6C v.3"], [str(tmp_path)]) == {}
    assert tree.config_device_types("not json") == []
    ctx = tree.Context(config_text=REAL_CONFIG)
    assert "dev:wb-mr6c-v.3_110" in by_id(tree.build_tree(ctx))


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


def test_empty_mod_ports_are_hidden():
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


def tcp(address, port, *devices, **kw):
    ports = [
        {
            "address": address,
            "port": port,
            "devices": [dict(zip(("device_type", "slave_id", "id"), d)) for d in devices],
            **kw,
        }
    ]
    return json.dumps({"ports": ports})


def test_wb_mio_over_tcp_is_one_mge_branch_with_serial_and_firmware():
    # real controller: no connected_to_mge, serial control in lower case, dm gives the port as "host:port"
    dm = {
        "devices": [
            {"port": {"path": "192.168.1.40:503"}, "cfg": {"slave_id": 247}, "fw": {"version": "1.7.0"}}
        ]
    }
    ctx = tree.Context(
        config_text=tcp("192.168.1.40", 503, ("wb_mio", "247")),
        cache={"/devices/wb_mio_247/controls/serial": "379033"},
        seen={"wb_mio_247"},
        dm_devices=tree.parse_dm_state(json.dumps(dm)),
    )
    nodes = by_id(tree.build_tree(ctx))
    gw = nodes["gw:192.168.1.40:503"]
    assert gw["name"] == "WB-MGE" and gw["props"]["mge"] is True and gw["status"] == "ok"
    assert "dev:wb_mio_247" not in nodes  # the gateway's own device is folded into the gateway node
    assert (gw["props"]["serial"], gw["props"]["fw"], gw["props"]["slave_id"]) == ("379033", "1.7.0", 247)
    assert gw["props"]["device_id"] == "wb_mio_247" and len(nodes) == 2


def test_mge_with_devices_behind_keeps_them_as_children():
    cfg = tcp("10.0.0.5", 502, ("wb_mio", "247"), ("wb-msw-v.3", "5"), connected_to_mge=True)
    nodes = by_id(tree.build_tree(tree.Context(config_text=cfg)))
    kids = [n for n in nodes.values() if n["parent"] == "gw:10.0.0.5:502"]
    assert len(kids) == 1 and kids[0]["props"]["model"] == "WB-MSW"


def test_two_tcp_ports_without_mge_stay_two_network_gateways():
    ports = [json.loads(tcp("10.0.0.9", p, ("wb-msw-v.3", str(p))))["ports"][0] for p in (502, 503)]
    nodes = tree.build_tree(tree.Context(config_text=json.dumps({"ports": ports})))
    assert sorted(n["id"] for n in nodes if n["kind"] == "gateway") == ["gw:10.0.0.9:502", "gw:10.0.0.9:503"]


def test_mge_gateway_with_a_dead_device_behind_is_partial():
    cfg = tcp("10.0.0.5", 502, ("wb_mio", "247", "wb_mio_247"), ("wb-msw-v.3", "5", "msw_5"))
    errors = {"msw_5": {"/devices/msw_5/meta/error": "r"}}
    nodes = by_id(tree.build_tree(tree.Context(config_text=cfg, seen={"wb_mio_247", "msw_5"}, errors=errors)))
    assert nodes["dev:msw_5"]["status"] == "error" and nodes["gw:10.0.0.5:502"]["status"] == "partial"


@pytest.mark.parametrize(
    "mio, expected",
    [
        ({"enabled": False}, "partial"),  # the gateway device is off: the dead device behind it still shows
        ({}, "partial"),  # nothing known about the gateway device (no MQTT topics): same
        ({"seen": True, "dead": True}, "error"),  # the gateway device itself does not answer
    ],
    ids=["disabled", "unknown", "dead"],
)
def test_gateway_status_is_the_worst_of_itself_and_what_is_behind(mio, expected):
    cfg = json.loads(tcp("10.0.0.5", 502, ("wb_mio", "247", "wb_mio_247"), ("wb-msw-v.3", "5", "msw_5")))
    cfg["ports"][0]["devices"][0]["enabled"] = mio.get("enabled", True)
    seen = {"msw_5"} | ({"wb_mio_247"} if mio.get("seen") else set())
    errors = {"msw_5": {"/devices/msw_5/meta/error": "r"}}
    if mio.get("dead"):
        errors["wb_mio_247"] = {"/devices/wb_mio_247/meta/error": "r"}
    nodes = by_id(tree.build_tree(tree.Context(config_text=json.dumps(cfg), seen=seen, errors=errors)))
    assert nodes["gw:10.0.0.5:502"]["status"] == expected


def test_a_node_over_the_limits_is_dropped_not_the_whole_tree(monkeypatch):
    fat = tree.node("fat", "device", "ctl", "x", **{"p%d" % i: i for i in range(tree.MAX_PROPS + 1)})
    monkeypatch.setattr(tree, "COLLECTORS", [lambda _ctx: [fat, tree.node("ok", "device", "ctl", "y")]])
    nodes = tree.build_tree(tree.Context())
    tree.validate(nodes)
    assert sorted(n["id"] for n in nodes) == ["ctl", "ok"]


def test_a_failing_collector_is_skipped(monkeypatch):
    def broken(_ctx):
        raise RuntimeError("boom")

    monkeypatch.setattr(tree, "COLLECTORS", [broken, lambda _ctx: [tree.node("ok", "device", "ctl", "y")]])
    assert [n["id"] for n in tree.build_tree(tree.Context())] == ["ctl", "ok"]
