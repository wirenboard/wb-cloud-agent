"""Device tree of the controller: ports, gateways, devices, ZigBee.

Pure functions, no MQTT or network access: the caller passes the wb-mqtt-serial config text and caches of the
retained topics. Every source of nodes is a *collector*: ``collector(ctx) -> list of nodes`` (a node is a dict with
``id``, ``kind``, ``parent``, ``name``, ``props`` and optionally ``status``); a new source (DALI, ...) is one more
function in ``COLLECTORS``. Nodes without ``status`` (ports, gateways, groups, the root) get it from their children.
Statuses: ``ok``, ``partial``, ``unknown``, ``error`` (a device that does not answer), ``offline`` (a gateway or
the controller itself that does not answer) and ``idle`` (not polled on purpose, never counted as bad). A container
is ``unknown`` without children, ``ok`` if all children are idle, ``error`` (``offline`` for a gateway) if all active
children are bad, ``partial`` if some are bad or partial, otherwise ``ok``; the root takes the worst child
(but is ``error`` where the child is ``offline``: it answers itself).
"""

import glob
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

SCHEMA_VERSION = (
    2  # 2: module nodes (slots), model/fw of the root; the cloud treats a missing/1 as the old flat tree
)
MAX_NODES = 500
MAX_DEPTH = 6
MAX_PROPS = 16
MAX_STR = 128
ROOT_ID = "ctl"
BAD = ("error", "offline")
# worst first; "idle" (not polled on purpose) is never bad
SEVERITY = ("offline", "error", "partial", "unknown", "ok")
MODEL_RE = re.compile(r"^(?:tpl\d+_)?(wb-[a-z0-9]+)", re.IGNORECASE)
ZIGBEE_BRIDGE_PREFIX = "zigbee2mqtt"  # assumption: the wb-mqtt-zigbee bridge devices start like this


@dataclass
class Context:
    """What the collectors may look at."""

    config_text: str = ""
    cache: dict[str, str] = field(default_factory=dict)  # retained Serial / FW Version values
    errors: dict[str, dict[str, str]] = field(
        default_factory=dict
    )  # device_id -> {topic: payload} of meta/error
    controls: dict[str, set[str]] = field(
        default_factory=dict
    )  # device_id -> names of its readable channels (no push buttons); empty = not known
    seen: set[str] = field(default_factory=set)  # device ids present in MQTT (/devices/<id>/meta)
    zigbee_devices: Optional[list] = None  # parsed zigbee2mqtt/bridge/devices, None = no zigbee
    zigbee_available: dict[str, bool] = field(default_factory=dict)  # friendly_name -> availability
    zigbee_bridge_online: Optional[bool] = None
    name: str = "Controller"
    hwconf: Optional[dict] = (
        None  # parsed /etc/wb-hardware.conf (slot -> {"module": ...}); None = no schema v2 data
    )
    slot_titles: dict[str, str] = field(
        default_factory=dict
    )  # slot_id -> "Internal slot 1" from the board files
    fw: str = ""
    model: str = ""  # board model, e.g. "Wiren Board 8.5" (device-tree), shown on the root
    dm_devices: dict[tuple[str, int], dict] = field(
        default_factory=dict
    )  # (port basename, slave_id) -> {"fw", "errors"} of wb-device-manager
    template_ids: dict[str, str] = field(
        default_factory=dict
    )  # device_type -> ``device.id`` of its template (MQTT id prefix)


HWCONF_PATH = "/etc/wb-hardware.conf"
BOARDS_DIR = "/usr/share/wb-hwconf-manager/boards"
TEMPLATE_DIRS = ("/usr/share/wb-mqtt-serial/templates", "/etc/wb-mqtt-serial.conf.d/templates")
MAX_DM_DEVICES = 500
DM_STATE_TOPIC = "/wb-device-manager/state"
MODEL_PATH = "/proc/device-tree/model"
FW_VERSION_PATH = "/etc/wb-fw-version"


def _clip(value, limit: int = MAX_STR) -> str:
    return str(value)[:limit] if value is not None else ""


def node(
    node_id: str, kind: str, parent: Optional[str], name: str, status: Optional[str] = None, **props
) -> dict:
    item = {
        "id": _clip(node_id),
        "kind": kind,
        "parent": parent,
        "name": _clip(name),
        "props": {k: v for k, v in props.items() if v is not None},
    }
    if status is not None:
        item["status"] = status
    return item


# --- Minimal parsing of wb-mqtt-serial config and retained values (needed by the collectors) ---
SERIAL_CONTROL = "Serial"
SERIAL_CONTROL_ALT = "serial"  # the WB-MGE / WB-MIO template names the control in lower case
FW_CONTROL = "FW Version"
ERR_LETTERS = "rwp"  # meta/error of wb-mqtt-serial: r = read, w = write, p = poll period missed


def strip_comments(text: str) -> str:
    """Remove // and /* */ comments outside of string literals."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _slave_id(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip(), 0)
        except ValueError:
            return None
    return None


def default_device_id(device_type: str, slave_id: Optional[int]) -> str:
    """MQTT id used when the config has no ``id`` (assumption: ``<type>_<slave_id>``)."""
    return "%s_%s" % (device_type.lower().replace(" ", "-"), slave_id if slave_id is not None else "")


def _cached(cache: dict[str, str], device_id: str, control: str) -> Optional[str]:
    value = cache.get("/devices/%s/controls/%s" % (device_id, control))
    return _clip(value) if value not in (None, "") else None


def cached_serial(cache: dict[str, str], device_id: str) -> Optional[str]:
    return _cached(cache, device_id, SERIAL_CONTROL) or _cached(cache, device_id, SERIAL_CONTROL_ALT)


CONTROL_ERROR_RE = re.compile(r"/controls/([^/]+)/meta/error$")


def device_health(ctx: Context, did: str) -> tuple[str, str, bool]:
    """(letters r/w, health, poll_late) of a device from its meta/error topics.

    health: ``error`` - the device does not answer (``r`` on the device or on all its readable channels, or on
    some channels when we do not know them all); ``partial`` - it answers, but some channels have ``r`` or
    there is a ``w``; ``ok`` otherwise. ``p`` (the poll period is missed) is a problem of the bus, not of the
    device: it is only reported as ``poll_late``.
    """
    wide, r_ctrls, w_ctrls, p_any = set(), set(), set(), False  # p_any: a "p" anywhere
    for topic, payload in ctx.errors.get(did, {}).items():
        letters = {ch for ch in str(payload) if ch in ERR_LETTERS}
        p_any = p_any or "p" in letters
        match = CONTROL_ERROR_RE.search(topic)
        if match is None:
            wide |= letters
            continue
        if "r" in letters:
            r_ctrls.add(match.group(1))
        if "w" in letters:
            w_ctrls.add(match.group(1))
    names = ctx.controls.get(did) or set()
    all_r = "r" in wide or (bool(r_ctrls) and (not names or names <= r_ctrls))
    err = "".join(ch for ch in "rw" if (ch in wide) or (ch == "r" and r_ctrls) or (ch == "w" and w_ctrls))
    if all_r:
        return err, "error", p_any
    if err:
        return err, "partial", p_any
    return err, "ok", p_any


def parse_config(text: str) -> dict:
    """The wb-mqtt-serial config as a dict; raises ValueError for anything else."""
    try:
        data = json.loads(strip_comments(text))
    except json.JSONDecodeError as exc:
        raise ValueError("bad wb-mqtt-serial config: %s" % exc) from exc
    if not isinstance(data, dict):
        raise ValueError("bad wb-mqtt-serial config: not an object")
    return data


def _dicts(items) -> list[dict]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


MGE_TYPES = {"wb_mio"}  # template of the WB-MGE / WB-MIO gateway: the gateway itself answers on its TCP port


def model_of(device_type: str) -> str:
    """``wb-msw-v.3`` -> ``WB-MSW``; an unknown template is returned as it is."""
    if device_type in MGE_TYPES:
        return "WB-MGE"
    match = MODEL_RE.match(device_type or "")
    return match.group(1).upper() if match else _clip(device_type)


class _Ids:
    """Unique ids in one snapshot: a repeated id gets ``~2``, ``~3``..."""

    def __init__(self, *reserved: str):
        self.used: set[str] = set(reserved)

    def get(self, base: str) -> str:
        base = _clip(base, MAX_STR - 4)
        candidate, n = base, 1
        while candidate in self.used:
            n += 1
            candidate = "%s~%d" % (base, n)
        self.used.add(candidate)
        return candidate


def _device_status(dev: dict, ctx: Context) -> str:
    if not dev["enabled"]:
        return "idle"
    if dev.get("health") in ("error", "partial"):
        return dev["health"]
    if dev.get("serial") or dev.get("fw") or dev["device_id"] in ctx.seen:
        return "ok"
    return "unknown"


def _template_device_id(ctx: Context, dtype: str, sid: Optional[int]) -> str:
    """wb-mqtt-serial names the MQTT device ``<device.id of the template>_<slave_id>``; no template - guess from the type."""
    prefix = ctx.template_ids.get(dtype)
    if prefix:
        return "%s_%s" % (prefix, sid if sid is not None else "")
    return default_device_id(dtype, sid)


def _tcp_gateway(port: dict, enabled: bool, ids: _Ids) -> tuple[dict, str]:
    """The node of a TCP gateway and the ``host:port`` that wb-device-manager calls its path."""
    addr = "%s:%s" % (_clip(port.get("address")), _clip(port.get("port")))
    raw_devs = port.get("devices") if isinstance(port.get("devices"), list) else []
    mge = port.get("connected_to_mge") is True or any(
        isinstance(d, dict) and d.get("device_type") in MGE_TYPES for d in raw_devs
    )
    props = {
        "address": _clip(port.get("address")),
        "port": port.get("port"),
        "enabled": enabled,
        "mge": mge,
        "modbus_tcp": port.get("port_type") == "modbus tcp",
    }
    name = "WB-MGE" if mge else "TCP " + addr  # MGE: the address is shown once, as the hint of the node
    return node(ids.get("gw:" + addr), "gateway", ROOT_ID, name, None if enabled else "idle", **props), addr


def _serial_port(port: dict, enabled: bool, ids: _Ids, ctx: Context) -> tuple[Optional[dict], str]:
    """The node of a serial port (``None``: nothing to show) and its basename."""
    path = _clip(port.get("path"))
    base = path.rsplit("/", 1)[-1] or "port"
    props = {"path": path, "enabled": enabled}
    for src, dst in (
        ("baud_rate", "baud"),
        ("parity", "parity"),
        ("data_bits", "data_bits"),
        ("stop_bits", "stop_bits"),
    ):
        if src in port:
            props[dst] = port[src]
    has_devices = isinstance(port.get("devices"), list) and bool(port["devices"])
    mod = _mod_number(base)
    if (
        mod
        and not enabled
        and not has_devices
        and isinstance(ctx.hwconf, dict)
        and "mod" + mod not in ctx.hwconf
    ):
        return None, base  # a disabled empty port of a slot with no module: nothing to show
    # a port without devices has nothing to check: not "unknown"
    status = None if enabled and has_devices else "idle"
    return node(ids.get("port:" + base), "port", ROOT_ID, _port_name(base), status, **props), base


def _device_props(dev: dict, dtype: str, sid: Optional[int], known: Optional[dict]) -> dict:
    props = {
        "slave_id": sid,
        "device_type": dtype,
        "model": model_of(dtype),
        "enabled": dev["enabled"],
        "device_id": dev["device_id"],
    }
    for key in ("serial", "fw", "err"):
        if dev[key]:
            props[key] = dev[key]
    if known and known.get("errors"):
        props["dm_errors"] = known["errors"]
    return props


def _gateway_status(own: str, children: list[str]) -> str:
    """The gateway answers (``own``) and may have dead devices behind it; each of the two can hide the other."""
    behind = _aggregate(children, "gateway")
    if own in BAD or own == "partial":
        return own if own in BAD else "partial"
    if behind in BAD or behind == "partial":
        return "partial"
    return "ok" if behind == "ok" else own


def _port_devices(
    ctx: Context, port: dict, enabled: bool, base: str, port_node: dict, ids: _Ids
) -> list[dict]:
    """Nodes of the devices of one port; ``late`` of the port counts devices whose poll period is missed."""
    gateway = port_node if port_node["kind"] == "gateway" else None
    out: list[dict] = []
    own_status = None  # the answer of the gateway itself (its wb_mio device)
    poll_late = 0
    for raw in _dicts(port.get("devices")):
        dtype = _clip(raw.get("device_type") or raw.get("template") or "")
        sid = _slave_id(raw.get("slave_id"))
        did = _clip(raw.get("id")) or _template_device_id(ctx, dtype, sid)
        err, health, late = device_health(ctx, did)
        poll_late += 1 if late else 0
        dev = {
            "device_id": did,
            "enabled": enabled and raw.get("enabled", True) is not False,
            "serial": cached_serial(ctx.cache, did),
            "fw": _cached(ctx.cache, did, FW_CONTROL),
            "err": err,
            "health": health,
        }
        known = ctx.dm_devices.get((base, sid))
        if known:
            dev["fw"] = dev["fw"] or known.get("fw", "")
        props = _device_props(dev, dtype, sid, known)
        if gateway is not None and dtype in MGE_TYPES:
            del props["enabled"]  # the gateway has its own
            gateway["props"].update({k: v for k, v in props.items() if v is not None})
            own_status = _device_status(dev, ctx) if enabled else None
            continue
        title = _clip(raw.get("name")) or props["model"] or did
        # the address is already in props["slave_id"]: the UI adds it in the language of the page
        out.append(
            node(ids.get("dev:" + did), "device", port_node["id"], title, _device_status(dev, ctx), **props)
        )
    if poll_late:
        port_node["props"]["late"] = poll_late  # the bus is too slow
    if gateway is not None and own_status is not None:
        gateway["status"] = _gateway_status(own_status, [n["status"] for n in out])
    return out


def _modbus_collector(ctx: Context) -> list[dict]:
    """Serial ports and TCP gateways of the wb-mqtt-serial config with their devices."""
    if not ctx.config_text:
        return []

    ids, out = _Ids(ROOT_ID), []
    for port in _dicts(parse_config(ctx.config_text).get("ports")):
        enabled = port.get("enabled", True) is not False
        if port.get("port_type") in ("tcp", "modbus tcp") or "address" in port:
            port_node, base = _tcp_gateway(port, enabled, ids)  # dm gives a TCP gateway as path "host:port"
        else:
            port_node, base = _serial_port(port, enabled, ids, ctx)
            if port_node is None:
                continue
        out.append(port_node)
        out.extend(_port_devices(ctx, port, enabled, base, port_node, ids))
    return out


def parse_dm_state(payload: str) -> dict[tuple[str, int], dict]:
    """/wb-device-manager/state -> {(port basename, slave_id): {"fw": "1.21.3", "errors": "text"}}; junk gives {}."""
    try:
        data = json.loads(payload)
    except ValueError:
        return {}
    devices = data.get("devices") if isinstance(data, dict) else None
    out: dict[tuple[str, int], dict] = {}
    for item in devices[:MAX_DM_DEVICES] if isinstance(devices, list) else []:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("port"), dict)
            or not isinstance(item.get("cfg"), dict)
        ):
            continue
        sid = _slave_id(item["cfg"].get("slave_id"))
        base = _clip(item["port"].get("path")).rsplit("/", 1)[-1]
        if sid is None or not base:
            continue
        fw = item.get("fw")
        entry = {"fw": _clip(fw.get("version")) if isinstance(fw, dict) and fw.get("version") else ""}
        errors = item.get("errors")
        texts = (
            [_clip(e.get("message") or e.get("id") if isinstance(e, dict) else e, 60) for e in errors[:5]]
            if isinstance(errors, list)
            else []
        )
        entry["errors"] = "; ".join(t for t in texts if t)
        out[(base, sid)] = entry
    return out


def _mod_number(base: str) -> Optional[str]:
    """``ttyMOD3`` -> ``"3"``."""
    match = re.match(r"^ttyMOD(\d+)$", base)
    return match.group(1) if match else None


def _port_name(base: str) -> str:
    match = re.match(r"^ttyRS485-(\d+)$", base)
    if match:
        return "RS-485-%s" % match.group(1)
    mod = _mod_number(base)
    return "MOD%s" % mod if mod else base


def _zigbee_status(dev: dict, avail: Optional[bool], bridge_online: Optional[bool] = None) -> str:
    if dev.get("disabled"):
        return "idle"
    if bridge_online is False or avail is False:  # a down bridge outweighs the retained availability
        return "offline"
    if dev.get("interview_state") not in (None, "SUCCESSFUL"):
        return "partial"
    return "ok" if avail is True else "unknown"


def _zigbee_collector(ctx: Context) -> list[dict]:
    """Devices from zigbee2mqtt/bridge/devices (the coordinator itself is not a device of the network)."""
    if ctx.zigbee_devices is None:
        return []
    out = [
        node(
            "grp:zigbee", "group", ROOT_ID, "ZigBee", "offline" if ctx.zigbee_bridge_online is False else None
        )
    ]
    ids = _Ids("grp:zigbee")
    for dev in ctx.zigbee_devices:
        if not isinstance(dev, dict) or dev.get("type") == "Coordinator":
            continue
        friendly = _clip(dev.get("friendly_name"))
        ieee = _clip(dev.get("ieee_address")) or friendly
        avail = ctx.zigbee_available.get(friendly)
        definition = dev.get("definition") if isinstance(dev.get("definition"), dict) else {}
        props = {
            "ieee": ieee,
            "zb_type": _clip(dev.get("type")),
            "vendor": _clip(definition.get("vendor")),
            "zb_model": _clip(definition.get("model")),
            "interview": _clip(dev.get("interview_state")),
            "available": avail,
        }
        out.append(
            node(
                ids.get("zb:" + ieee),
                "device",
                "grp:zigbee",
                friendly or ieee,
                _zigbee_status(dev, avail, ctx.zigbee_bridge_online),
                **props
            )
        )
    return out


def _slot_kind(slot: str) -> str:
    if slot.startswith("extio"):
        return "extio"
    return "wbc" if slot.startswith("wbc") else "internal"


def _module_collector(ctx: Context) -> list[dict]:
    """Expansion modules chosen in /etc/wb-hardware.conf (a configuration, not a detection)."""
    if not isinstance(ctx.hwconf, dict):
        return []
    out = []
    for slot in sorted(ctx.hwconf):
        entry = ctx.hwconf[slot]
        module = _clip(entry.get("module") if isinstance(entry, dict) else entry)
        if not module:
            continue
        options = (
            entry.get("options") if isinstance(entry, dict) and isinstance(entry.get("options"), dict) else {}
        )
        props = {
            "slot": _clip(slot),
            "slot_title": _clip(ctx.slot_titles.get(slot) or slot),
            "module": module,
            "slot_kind": _slot_kind(slot),
        }
        channels = options.get("channels")
        if isinstance(channels, int) and not isinstance(channels, bool) and module.startswith("wbio"):
            props["channels"] = channels
        status = None
        if module.endswith("-knx"):  # driver wb-mqtt-knx: its /devices/knx exists -> the service works
            status = "ok" if "knx" in ctx.seen else "unknown"
        out.append(node("mod:" + _clip(slot, MAX_STR - 4), "module", ROOT_ID, module, status, **props))
    return out


def _attach_to_modules(nodes: list[dict]) -> None:
    """Ports ttyMOD<n> go under the module of slot mod<n>; the ZigBee bridge under the zigbee module."""
    modules = {n["id"]: n for n in nodes if n["kind"] == "module"}
    if not modules:
        return
    zigbee = next((m for m in modules.values() if "zigbee" in m["props"].get("module", "")), None)
    for item in nodes:
        if item["kind"] == "port":
            mod = _mod_number(_clip(item["props"].get("path")).rsplit("/", 1)[-1])
            if mod and "mod:mod" + mod in modules:
                item["parent"] = "mod:mod" + mod
        elif item["id"] == "grp:zigbee" and zigbee is not None:
            item["parent"] = zigbee["id"]


def _controller_props(ctx: Context) -> dict:
    props = {}
    if ctx.fw:
        props["fw"] = _clip(ctx.fw)
    if ctx.model:
        props["model"] = _clip(ctx.model, 64)
    return props


COLLECTORS: list[Callable[[Context], list[dict]]] = [
    _module_collector,
    _modbus_collector,
    _zigbee_collector,
]


def _aggregate(children: list[str], kind: str) -> str:
    """Status of a container from the statuses of its children (see the module docstring)."""
    if not children:
        return "unknown"
    active = [c for c in children if c != "idle"]
    if not active:
        return "ok"
    if all(c in BAD for c in active):
        return "offline" if kind == "gateway" else "error"
    if any(c in BAD or c == "partial" for c in active):
        return "partial"
    if all(c == "unknown" for c in active):
        return "unknown"
    return "ok"


def _root_status(children: list[str]) -> str:
    """The worst child, but the controller answers, so a dead gateway or ZigBee makes it ``error``, not ``offline``."""
    present = [c for c in children if c != "idle"]
    worst = next((level for level in SEVERITY if level in present), "ok" if children else "unknown")
    return "error" if worst == "offline" else worst


def compute_statuses(nodes: list[dict]) -> None:
    """Fill ``status`` of the nodes that do not have it, bottom-up."""
    kids: dict[str, list[dict]] = {}
    for item in nodes:
        kids.setdefault(item["parent"], []).append(item)

    def visit(item: dict) -> str:
        child_status = []
        for child in kids.get(item["id"], []):
            status = visit(child)
            # a module we cannot check (GPS, WBIO, 4G) is not a reason to doubt the whole controller
            if not (item["kind"] == "controller" and child["kind"] == "module" and status == "unknown"):
                child_status.append(status)
        if "status" not in item:
            item["status"] = (
                _root_status(child_status)
                if item["kind"] == "controller"
                else _aggregate(child_status, item["kind"])
            )
        return item["status"]

    for root in kids.get(None, []):
        visit(root)


def build_tree(ctx: Context) -> list[dict]:
    """The flat list of nodes (root first). A broken collector is skipped, except a broken wb-mqtt-serial config."""
    root_props = _controller_props(ctx) if ctx.hwconf is not None else {}
    nodes = [node(ROOT_ID, "controller", None, ctx.name, **root_props)]
    for collect in COLLECTORS:
        try:
            nodes.extend(collect(ctx))
        except Exception as exc:  # pylint:disable=broad-exception-caught
            if collect is _modbus_collector:  # a broken wb-mqtt-serial config is reported, not hidden
                nodes[0]["status"] = "error"
                nodes[0]["props"]["config_error"] = _clip(str(exc))
            logging.exception("device tree: %s failed, its nodes are skipped", collect.__name__)
    _attach_to_modules(nodes)
    nodes = [n for n in nodes[:MAX_NODES] if _within_limits(n)]  # one bad node must not drop the whole tree
    ids = {n["id"] for n in nodes}
    nodes = [
        n for n in nodes if n["parent"] is None or n["parent"] in ids
    ]  # a cut-off parent drops its children
    compute_statuses(nodes)
    return nodes


def _within_limits(item: dict) -> bool:
    return len(item["id"]) <= MAX_STR and len(item["name"]) <= MAX_STR and len(item["props"]) <= MAX_PROPS


def validate(nodes: list[dict]) -> None:
    """The cloud-side contract; raises ValueError."""
    if not nodes or len(nodes) > MAX_NODES:
        raise ValueError("bad number of nodes")
    by_id = {n["id"]: n for n in nodes}
    if len(by_id) != len(nodes):
        raise ValueError("duplicate id")
    roots = [n for n in nodes if n["parent"] is None]
    if len(roots) != 1:
        raise ValueError("need exactly one root")
    for item in nodes:
        if not _within_limits(item):
            raise ValueError("limits: %s" % item["id"])
        depth, cur = 1, item
        while cur["parent"] is not None:
            if cur["parent"] not in by_id:
                raise ValueError("unknown parent of %s" % item["id"])
            cur = by_id[cur["parent"]]
            depth += 1
            if depth > MAX_DEPTH:
                raise ValueError("too deep or a cycle at %s" % item["id"])


def tree_hash(nodes: list[dict]) -> str:
    canon = json.dumps(sorted(nodes, key=lambda n: n["id"]), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()


def tree_message(nodes: list[dict]) -> dict:
    return {"h": tree_hash(nodes), "v": SCHEMA_VERSION, "nodes": nodes}


def read_template_ids(dtypes, dirs=TEMPLATE_DIRS) -> dict[str, str]:
    """device_type -> ``device.id`` for the wanted types, from the wb-mqtt-serial templates (only files that mention a type are parsed)."""
    wanted = {t for t in dtypes if t}
    found: dict[str, str] = {}
    for directory in dirs:
        for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
            if not wanted - set(found):
                return found
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                if not any('"%s"' % t in text for t in wanted - set(found)):
                    continue
                data = json.loads(strip_comments(text))
                dev_id = data["device"]["id"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            dtype = data.get("device_type")
            if dtype in wanted and isinstance(dev_id, str) and dev_id:
                found.setdefault(dtype, dev_id)
    return found


def config_device_types(config_text: str) -> list[str]:
    """device_type of every device of the wb-mqtt-serial config (empty list for a broken config)."""
    try:
        ports = _dicts(parse_config(config_text).get("ports"))
    except ValueError:
        return []
    devices = [dev for port in ports for dev in _dicts(port.get("devices"))]
    types = [dev.get("device_type") or dev.get("template") for dev in devices[:MAX_NODES]]
    return [_clip(t) for t in types if isinstance(t, str)]


def read_hwconf(path: str = HWCONF_PATH) -> Optional[dict]:
    """/etc/wb-hardware.conf as a dict; a missing/broken file is ``None`` (the old flat tree), not an error."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_slot_titles(boards_dir: str = BOARDS_DIR) -> dict[str, str]:
    """slot_id -> title from the board files; the first board that names a slot wins (titles are the same across boards)."""
    titles: dict[str, str] = {}
    for path in sorted(glob.glob(os.path.join(boards_dir, "*.conf"))):
        try:
            with open(path, encoding="utf-8") as fh:
                slots = json.load(fh).get("slots")
        except (OSError, ValueError, AttributeError):
            continue
        for slot in slots if isinstance(slots, list) else []:
            if isinstance(slot, dict) and isinstance(slot.get("slot_id"), str) and slot.get("name"):
                titles.setdefault(slot["slot_id"], _clip(slot["name"]))
    return titles


def read_fw_version(path: str = FW_VERSION_PATH) -> str:
    """Firmware build stamp of the controller (/etc/wb-fw-version, one line); empty when missing or not printable."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(100)
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace").strip()
    return text[:36] if text.isprintable() and "\n" not in text else ""


def read_model(path: str = MODEL_PATH) -> str:
    """Board model from the device tree (a NUL-terminated string); empty when unknown."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(200)
    except OSError:
        return ""
    return raw.split(b"\0")[0].decode("utf-8", "replace").strip()[:64]
