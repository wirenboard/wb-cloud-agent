"""Device tree of the controller: ports, gateways, devices, ZigBee, system devices.

Pure functions, no MQTT or network access: the caller passes the wb-mqtt-serial config text and caches of the
retained topics. Every source of nodes is a *collector*: ``collector(ctx) -> list of nodes`` (a node is a dict with
``id``, ``kind``, ``parent``, ``name``, ``props`` and optionally ``status``); a new source (DALI, ...) is one more
function in ``COLLECTORS``. Nodes without ``status`` (ports, gateways, groups, the root) get it from their children.
Statuses: ``ok``, ``partial``, ``unknown``, ``error`` (a device that does not answer), ``offline`` (a gateway or
the controller itself that does not answer) and ``idle`` (not polled on purpose, never counted as bad). A container
is ``unknown`` without children, ``ok`` if all children are idle, ``error`` (``offline`` for a gateway) if all active
children are bad, ``partial`` if some are bad or partial, otherwise ``ok``; the root takes the worst child.
"""

import glob
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

SCHEMA_VERSION = (
    2  # 2: module nodes (slots), controller health; the cloud treats a missing/1 as the old flat tree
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
    cache: Dict[str, str] = field(default_factory=dict)  # retained Serial / FW Version values
    errors: Dict[str, Dict[str, str]] = field(
        default_factory=dict
    )  # device_id -> {topic: payload} of meta/error
    controls: Dict[str, Set[str]] = field(
        default_factory=dict
    )  # device_id -> names of its readable channels (no push buttons); empty = not known
    seen: Set[str] = field(default_factory=set)  # device ids present in MQTT (/devices/<id>/meta)
    zigbee_devices: Optional[list] = None  # parsed zigbee2mqtt/bridge/devices, None = no zigbee
    zigbee_available: Dict[str, bool] = field(default_factory=dict)  # friendly_name -> availability
    zigbee_bridge_online: Optional[bool] = None
    name: str = "Controller"
    hwconf: Optional[dict] = (
        None  # parsed /etc/wb-hardware.conf (slot -> {"module": ...}); None = no schema v2 data
    )
    slot_titles: Dict[str, str] = field(
        default_factory=dict
    )  # slot_id -> "Internal slot 1" from the board files
    health: Dict[str, object] = field(
        default_factory=dict
    )  # mem_pct, disk_pct, temp_c, power (any may be missing)
    fw: str = ""
    model: str = ""  # board model, e.g. "Wiren Board 8.5" (device-tree), shown on the root
    dm_devices: Dict[Tuple[str, int], dict] = field(
        default_factory=dict
    )  # (port basename, slave_id) -> {"fw", "errors"} of wb-device-manager
    template_ids: Dict[str, str] = field(
        default_factory=dict
    )  # device_type -> ``device.id`` of its template (MQTT id prefix)


HWCONF_PATH = "/etc/wb-hardware.conf"
BOARDS_DIR = "/usr/share/wb-hwconf-manager/boards"
TEMPLATE_DIRS = ("/usr/share/wb-mqtt-serial/templates", "/etc/wb-mqtt-serial.conf.d/templates")
MAX_SYSTEM_NAMES = 120  # chars of the root's ``system_devices`` prop
MAX_DM_DEVICES = 500
DM_STATE_TOPIC = "/wb-device-manager/state"
DRIVER_DEVICES = {"knx"}  # /devices/<id> that belong to a module, not to the controller itself


def _s(value, limit: int = MAX_STR) -> str:
    return str(value)[:limit] if value is not None else ""


def node(
    node_id: str, kind: str, parent: Optional[str], name: str, status: Optional[str] = None, **props
) -> dict:
    item = {
        "id": _s(node_id),
        "kind": kind,
        "parent": parent,
        "name": _s(name),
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
    out: List[str] = []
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
    """MQTT id used when the config has no ``id`` (assumption: ``<type>_<slave_id>``, see QUESTIONS 937)."""
    return "%s_%s" % (device_type.lower().replace(" ", "-"), slave_id if slave_id is not None else "")


def _cached(cache: Dict[str, str], device_id: str, control: str) -> Optional[str]:
    value = cache.get("/devices/%s/controls/%s" % (device_id, control))
    return _s(value) if value not in (None, "") else None


def cached_serial(cache: Dict[str, str], device_id: str) -> Optional[str]:
    return _cached(cache, device_id, SERIAL_CONTROL) or _cached(cache, device_id, SERIAL_CONTROL_ALT)


def merge_errors(payloads) -> str:
    """Letters r/w/p found in the given meta/error payloads, in a fixed order; anything else is dropped."""
    seen = set()
    for payload in payloads:
        seen.update(ch for ch in str(payload) if ch in ERR_LETTERS)
    return "".join(ch for ch in ERR_LETTERS if ch in seen)


CONTROL_ERROR_RE = re.compile(r"/controls/([^/]+)/meta/error$")


def device_health(ctx: Context, did: str) -> Tuple[str, str, bool]:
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


def _config_devices(text: str) -> List[dict]:
    """Devices of the config text; raises ValueError for non-JSON content."""
    try:
        data = json.loads(strip_comments(text))
    except json.JSONDecodeError as exc:
        raise ValueError("bad wb-mqtt-serial config: %s" % exc) from exc
    if not isinstance(data, dict):
        raise ValueError("bad wb-mqtt-serial config: not an object")
    result: List[dict] = []
    ports = data.get("ports")
    for port in ports if isinstance(ports, list) else []:
        devices = port.get("devices") if isinstance(port, dict) else None
        for dev in devices if isinstance(devices, list) else []:
            if isinstance(dev, dict) and len(result) < MAX_NODES:
                result.append({"device_type": _s(dev.get("device_type") or dev.get("template") or "")})
    return result


MGE_TYPES = {"wb_mio"}  # template of the WB-MGE / WB-MIO gateway: the gateway itself answers on its TCP port


def model_of(device_type: str) -> str:
    """``wb-msw-v.3`` -> ``WB-MSW``; an unknown template is returned as it is."""
    if device_type in MGE_TYPES:
        return "WB-MGE"
    match = MODEL_RE.match(device_type or "")
    return match.group(1).upper() if match else _s(device_type)


class _Ids:
    """Unique ids in one snapshot: a repeated id gets ``~2``, ``~3``..."""

    def __init__(self):
        self.used: Set[str] = set()

    def get(self, base: str) -> str:
        base = _s(base, MAX_STR - 4)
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


def _modbus_collector(ctx: Context) -> List[dict]:
    """Serial ports and TCP gateways of the wb-mqtt-serial config with their devices."""
    if not ctx.config_text:
        return []

    data = json.loads(strip_comments(ctx.config_text))
    if not isinstance(data, dict):
        raise ValueError("bad wb-mqtt-serial config: not an object")
    ids, out = _Ids(), []
    ids.used.add(ROOT_ID)
    ports = data.get("ports")
    for port in ports if isinstance(ports, list) else []:
        if not isinstance(port, dict):
            continue
        enabled = port.get("enabled", True) is not False
        is_tcp = port.get("port_type") in ("tcp", "modbus tcp") or "address" in port
        gateway = None
        if is_tcp:
            addr = "%s:%s" % (_s(port.get("address")), _s(port.get("port")))
            pid = ids.get("gw:" + addr)
            props = {"address": _s(port.get("address")), "port": port.get("port"), "enabled": enabled}
            raw_devs = port.get("devices") if isinstance(port.get("devices"), list) else []
            props["mge"] = port.get("connected_to_mge") is True or any(
                isinstance(d, dict) and d.get("device_type") in MGE_TYPES for d in raw_devs
            )
            base = addr  # wb-device-manager gives a TCP gateway as port.path = "host:port"
            props["modbus_tcp"] = port.get("port_type") == "modbus tcp"
            name = (
                "WB-MGE" if props["mge"] else "TCP " + addr
            )  # MGE: the address is shown once, as the hint of the node
            gateway = node(pid, "gateway", ROOT_ID, name, None if enabled else "idle", **props)
            out.append(gateway)
        else:
            path = _s(port.get("path"))
            base = path.rsplit("/", 1)[-1] or "port"
            pid = ids.get("port:" + base)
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
            mod = re.match(r"^ttyMOD(\d+)$", base)
            if (
                mod
                and not enabled
                and not has_devices
                and isinstance(ctx.hwconf, dict)
                and "mod" + mod.group(1) not in ctx.hwconf
            ):
                continue  # a disabled empty port of a slot with no module: nothing to show
            # a port without devices has nothing to check: not "unknown"
            out.append(
                node(
                    pid,
                    "port",
                    ROOT_ID,
                    _port_name(base),
                    None if enabled and has_devices else "idle",
                    **props
                )
            )
        devices = port.get("devices")
        port_node = gateway if gateway is not None else out[-1]
        poll_late = 0
        for raw in devices if isinstance(devices, list) else []:
            if not isinstance(raw, dict):
                continue
            dtype = _s(raw.get("device_type") or raw.get("template") or "")
            sid = _slave_id(raw.get("slave_id"))
            did = _s(raw.get("id")) or _template_device_id(ctx, dtype, sid)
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
            model = model_of(dtype)
            if gateway is not None and dtype in MGE_TYPES:
                # the device of the gateway itself is the gateway: its data go to the gateway node, children are only what is behind it
                gprops = gateway["props"]
                gprops.update({"slave_id": sid, "device_type": dtype, "model": model, "device_id": did})
                for key in ("serial", "fw", "err"):
                    if dev[key]:
                        gprops[key] = dev[key]
                if known and known.get("errors"):
                    gprops["dm_errors"] = known["errors"]
                gateway["props"] = {k: v for k, v in gprops.items() if v is not None}
                if enabled:
                    gateway["status"] = _device_status(dev, ctx)
                continue
            dprops = {
                "slave_id": sid,
                "device_type": dtype,
                "model": model,
                "enabled": dev["enabled"],
                "device_id": did,
            }
            for key in ("serial", "fw", "err"):
                if dev[key]:
                    dprops[key] = dev[key]
            if known and known.get("errors"):
                dprops["dm_errors"] = known["errors"]
            title = _s(raw.get("name")) or model or did
            # the address is already in props["slave_id"]: the UI adds it in the language of the page
            out.append(node(ids.get("dev:" + did), "device", pid, title, _device_status(dev, ctx), **dprops))
        if poll_late:
            port_node["props"]["late"] = poll_late  # devices whose poll period is missed: the bus is too slow
    return _merge_mge_hosts(out)


MGE_BUS_BY_PORT = {502: 1, 503: 2}  # WB-MGE: RS-485 1 is TCP 502, RS-485 2 is TCP 503


def _merge_mge_hosts(out: List[dict]) -> List[dict]:
    """Several TCP ports of one host with a WB-MGE among them: one gateway ``gw:<host>`` with a bus ``bus:<host>:<port>`` per port."""
    groups: Dict[str, List[dict]] = {}
    for item in out:
        if item["kind"] == "gateway" and item["props"].get("address"):
            groups.setdefault(item["props"]["address"], []).append(item)
    merged: Dict[str, str] = {}  # old gateway id -> bus id
    drop: Set[str] = set()
    buses: List[dict] = []
    used = {n["id"] for n in out}
    has_kids = {n["parent"] for n in out}
    for host, gws in groups.items():
        mge = [g for g in gws if g["props"].get("mge")]
        head_id = _s("gw:" + host)
        if len(gws) < 2 or not mge or (head_id in used and head_id != mge[0]["id"]):
            continue
        head = mge[0]
        for g in sorted(
            gws, key=lambda x: (not isinstance(x["props"].get("port"), int), x["props"].get("port") or 0)
        ):
            port = g["props"].get("port")
            number = MGE_BUS_BY_PORT.get(port)
            name = "WB-MGE · RS-485 %d (:%s)" % (number, port) if number else "TCP :%s" % port
            enabled = g["props"].get("enabled", True)
            idle = not enabled or g["id"] not in has_kids  # a bus with nothing on it has nothing to check
            bprops = {"address": host, "port": port, "enabled": enabled, "bus": number}
            buses.append(
                node("bus:%s:%s" % (host, port), "port", head_id, name, "idle" if idle else None, **bprops)
            )
            merged[g["id"]] = buses[-1]["id"]
            if g is not head:
                drop.add(g["id"])
        head["props"].pop("port", None)  # the port is a property of the bus now
    result = []
    for item in out:
        if item["id"] in drop:
            continue
        if item["parent"] in merged:
            item["parent"] = merged[item["parent"]]
        if item["id"] in merged and item["kind"] == "gateway":
            item["id"] = _s("gw:" + item["props"]["address"])
        result.append(item)
    return result + buses


def parse_dm_state(payload: str) -> Dict[Tuple[str, int], dict]:
    """/wb-device-manager/state -> {(port basename, slave_id): {"fw": "1.21.3", "errors": "text"}}; junk gives {}."""
    try:
        data = json.loads(payload)
    except ValueError:
        return {}
    devices = data.get("devices") if isinstance(data, dict) else None
    out: Dict[Tuple[str, int], dict] = {}
    for item in devices[:MAX_DM_DEVICES] if isinstance(devices, list) else []:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("port"), dict)
            or not isinstance(item.get("cfg"), dict)
        ):
            continue
        sid = _slave_id(item["cfg"].get("slave_id"))
        base = _s(item["port"].get("path")).rsplit("/", 1)[-1]
        if sid is None or not base:
            continue
        fw = item.get("fw")
        entry = {"fw": _s(fw.get("version")) if isinstance(fw, dict) and fw.get("version") else ""}
        errors = item.get("errors")
        texts = (
            [_s(e.get("message") or e.get("id") if isinstance(e, dict) else e, 60) for e in errors[:5]]
            if isinstance(errors, list)
            else []
        )
        entry["errors"] = "; ".join(t for t in texts if t)
        out[(base, sid)] = entry
    return out


def _port_name(base: str) -> str:
    match = re.match(r"^ttyRS485-(\d+)$", base)
    if match:
        return "RS-485-%s" % match.group(1)
    match = re.match(r"^ttyMOD(\d+)$", base)
    return "MOD%s" % match.group(1) if match else base


def _zigbee_status(dev: dict, avail: Optional[bool], bridge_online: Optional[bool] = None) -> str:
    if dev.get("disabled"):
        return "idle"
    if (
        bridge_online is False
    ):  # the bridge is down: nothing behind it can be reached, whatever the retained availability says
        return "offline"
    if avail is False:
        return "offline"
    if dev.get("interview_state") not in (None, "SUCCESSFUL"):
        return "partial"
    return "ok" if avail is True else "unknown"


def _zigbee_collector(ctx: Context) -> List[dict]:
    """Devices from zigbee2mqtt/bridge/devices (the coordinator itself is not a device of the network)."""
    if ctx.zigbee_devices is None:
        return []
    out = [
        node(
            "grp:zigbee", "group", ROOT_ID, "ZigBee", "offline" if ctx.zigbee_bridge_online is False else None
        )
    ]
    ids = _Ids()
    ids.used.add("grp:zigbee")
    for dev in ctx.zigbee_devices:
        if not isinstance(dev, dict) or dev.get("type") == "Coordinator":
            continue
        friendly = _s(dev.get("friendly_name"))
        ieee = _s(dev.get("ieee_address")) or friendly
        avail = ctx.zigbee_available.get(friendly)
        definition = dev.get("definition") if isinstance(dev.get("definition"), dict) else {}
        props = {
            "ieee": ieee,
            "zb_type": _s(dev.get("type")),
            "vendor": _s(definition.get("vendor")),
            "zb_model": _s(definition.get("model")),
            "interview": _s(dev.get("interview_state")),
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


def _module_collector(ctx: Context) -> List[dict]:
    """Expansion modules chosen in /etc/wb-hardware.conf (a configuration, not a detection)."""
    if not isinstance(ctx.hwconf, dict):
        return []
    out = []
    for slot in sorted(ctx.hwconf):
        entry = ctx.hwconf[slot]
        module = _s(entry.get("module") if isinstance(entry, dict) else entry)
        if not module or not isinstance(slot, str):
            continue
        options = (
            entry.get("options") if isinstance(entry, dict) and isinstance(entry.get("options"), dict) else {}
        )
        props = {
            "slot": _s(slot),
            "slot_title": _s(ctx.slot_titles.get(slot) or slot),
            "module": module,
            "slot_kind": _slot_kind(slot),
        }
        channels = options.get("channels")
        if isinstance(channels, int) and not isinstance(channels, bool) and module.startswith("wbio"):
            props["channels"] = channels
        status = None
        if module.endswith("-knx"):  # driver wb-mqtt-knx: its /devices/knx exists -> the service works
            status = "ok" if "knx" in ctx.seen else "unknown"
        out.append(node("mod:" + _s(slot, MAX_STR - 4), "module", ROOT_ID, module, status, **props))
    return out


def _attach_to_modules(nodes: List[dict]) -> None:
    """Ports ttyMOD<n> go under the module of slot mod<n>; the ZigBee bridge under the zigbee module."""
    modules = {n["id"]: n for n in nodes if n["kind"] == "module"}
    if not modules:
        return
    zigbee = next((m for m in modules.values() if "zigbee" in m["props"].get("module", "")), None)
    for item in nodes:
        if item["kind"] == "port":
            match = re.match(r"^ttyMOD(\d+)$", _s(item["props"].get("path")).rsplit("/", 1)[-1])
            if match and "mod:mod" + match.group(1) in modules:
                item["parent"] = "mod:mod" + match.group(1)
        elif item["id"] == "grp:zigbee" and zigbee is not None:
            item["parent"] = zigbee["id"]


def _controller_props(ctx: Context) -> dict:
    """Root props of the schema v2: health numbers and the system devices (information only, not tree nodes)."""
    props = {}
    for key in ("mem_pct", "disk_pct", "temp_c", "power"):
        value = ctx.health.get(key)
        if value is not None:
            props[key] = value
    if ctx.fw:
        props["fw"] = _s(ctx.fw)
    if ctx.model:
        props["model"] = _s(ctx.model, 64)
    names = _system_names(ctx)
    if names:
        props["system_count"] = len(names)
        props["system_devices"] = _join_names(names)
    return props


def _join_names(names: List[str]) -> str:
    """Whole names only; what does not fit is counted: "a, b, ... +3"."""
    out: List[str] = []
    for i, name in enumerate(names):
        rest = len(names) - i - 1
        tail = ", ... +%d" % rest if rest else ""
        if len(", ".join(out + [name])) + len(tail) > MAX_SYSTEM_NAMES:
            return ", ".join(out) + ", ... +%d" % (len(names) - i) if out else name[:MAX_SYSTEM_NAMES]
        out.append(name)
    return ", ".join(out)


def _system_names(ctx: Context) -> List[str]:
    """Devices that are in MQTT but not in the serial config and not ZigBee: wb-gpio, wb-adc, ..."""
    configured = set()
    try:
        for dev in _modbus_collector(ctx):
            if dev["kind"] in ("device", "gateway") and dev["props"].get("device_id"):
                configured.add(dev["props"]["device_id"])
    except ValueError:
        pass
    names = sorted(d for d in ctx.seen if d not in configured and not d.startswith(ZIGBEE_BRIDGE_PREFIX))
    if (
        ctx.hwconf is not None
    ):  # schema v2: the driver of a module that is in the config is not a system device
        modules = " ".join(_s(e.get("module") if isinstance(e, dict) else e) for e in ctx.hwconf.values())
        names = [d for d in names if not (d in DRIVER_DEVICES and "-" + d in modules)]
    return names


def _system_collector(ctx: Context) -> List[dict]:
    """Schema 1 only: the "System" group. In schema 2 the system devices are information of the root (props)."""
    names = _system_names(ctx)
    if not names or ctx.hwconf is not None:
        return []
    out = [node("grp:system", "group", ROOT_ID, "System")]
    for did in names:
        err, health, _late = device_health(ctx, did)
        props = {"device_id": did}
        if err:
            props["err"] = err
        out.append(node("sys:" + did, "device", "grp:system", did, health, **props))
    return out


COLLECTORS: List[Callable[[Context], List[dict]]] = [
    _module_collector,
    _modbus_collector,
    _zigbee_collector,
    _system_collector,
]


def _aggregate(children: List[str], kind: str) -> str:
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


def _root_status(children: List[str]) -> str:
    present = [c for c in children if c != "idle"]
    for level in SEVERITY:
        if level in present:
            return level
    return "ok" if children else "unknown"


def compute_statuses(nodes: List[dict]) -> None:
    """Fill ``status`` of the nodes that do not have it, bottom-up."""
    kids: Dict[str, List[dict]] = {}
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


def build_tree(
    ctx: Context, collectors: Optional[List[Callable[[Context], List[dict]]]] = None
) -> List[dict]:
    """The flat list of nodes (root first). A broken collector is skipped, except a broken wb-mqtt-serial config."""
    root_props = _controller_props(ctx) if ctx.hwconf is not None else {}
    nodes = [node(ROOT_ID, "controller", None, ctx.name, **root_props)]
    for collect in COLLECTORS if collectors is None else collectors:
        nodes.extend(collect(ctx))
    _attach_to_modules(nodes)
    nodes = nodes[:MAX_NODES]
    ids = {n["id"] for n in nodes}
    nodes = [
        n for n in nodes if n["parent"] is None or n["parent"] in ids
    ]  # a cut-off parent drops its children
    compute_statuses(nodes)
    return nodes


def validate(nodes: List[dict]) -> None:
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
        if len(item["id"]) > MAX_STR or len(item["name"]) > MAX_STR or len(item["props"]) > MAX_PROPS:
            raise ValueError("limits: %s" % item["id"])
        depth, cur = 1, item
        while cur["parent"] is not None:
            if cur["parent"] not in by_id:
                raise ValueError("unknown parent of %s" % item["id"])
            cur = by_id[cur["parent"]]
            depth += 1
            if depth > MAX_DEPTH:
                raise ValueError("too deep or a cycle at %s" % item["id"])


def tree_hash(nodes: List[dict]) -> str:
    canon = json.dumps(sorted(nodes, key=lambda n: n["id"]), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()


def tree_message(nodes: List[dict]) -> dict:
    return {"h": tree_hash(nodes), "v": SCHEMA_VERSION, "nodes": nodes}


def read_template_ids(dtypes, dirs=TEMPLATE_DIRS) -> Dict[str, str]:
    """device_type -> ``device.id`` for the wanted types, from the wb-mqtt-serial templates (only files that mention a type are parsed)."""
    wanted = {t for t in dtypes if t}
    found: Dict[str, str] = {}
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


def config_device_types(config_text: str) -> List[str]:
    """device_type of every device of the wb-mqtt-serial config (empty list for a broken config)."""
    try:
        return [
            d["device_type"] for d in _config_devices(config_text) if isinstance(d.get("device_type"), str)
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def read_hwconf(path: str = HWCONF_PATH) -> Optional[dict]:
    """/etc/wb-hardware.conf as a dict; a missing/broken file is ``None`` (the old flat tree), not an error."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_slot_titles(boards_dir: str = BOARDS_DIR) -> Dict[str, str]:
    """slot_id -> title from the board files; the first board that names a slot wins (titles are the same across boards)."""
    titles: Dict[str, str] = {}
    for path in sorted(glob.glob(os.path.join(boards_dir, "*.conf"))):
        try:
            with open(path, encoding="utf-8") as fh:
                slots = json.load(fh).get("slots")
        except (OSError, ValueError, AttributeError):
            continue
        for slot in slots if isinstance(slots, list) else []:
            if isinstance(slot, dict) and isinstance(slot.get("slot_id"), str) and slot.get("name"):
                titles.setdefault(slot["slot_id"], _s(slot["name"]))
    return titles


MODEL_PATH = "/proc/device-tree/model"
FW_VERSION_PATH = "/etc/wb-fw-version"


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


HEALTH_TOPICS = {
    "/devices/metrics/controls/ram_used": "ram_used",
    "/devices/metrics/controls/ram_total": "ram_total",
    "/devices/metrics/controls/dev_root_used_space": "root_used",
    "/devices/metrics/controls/dev_root_total_space": "root_total",
    "/devices/hwmon/controls/Board Temperature": "board_temp",
}


HEALTH_HYSTERESIS = (
    1.0  # units beyond the half-step before a rounded value moves; stops flapping on a bucket edge
)


def _bucket(raw: float, prev: Optional[object]) -> int:
    """Round to 5, but keep the previous bucket while the raw value is within half a step + hysteresis of it."""
    if isinstance(prev, int) and abs(raw - prev) < 2.5 + HEALTH_HYSTERESIS:
        return prev
    return 5 * round(raw / 5)


def health_from_topics(values: Dict[str, str], prev: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """Controller card numbers from the controller's own topics (wb-mqtt-metrics, hwmon); rounded to 5.

    `prev` is the result of the previous call: a value close to the old bucket edge keeps the old bucket."""
    prev = prev or {}

    def num(key: str) -> Optional[float]:
        try:
            return float(values[key])
        except (KeyError, ValueError, TypeError):
            return None

    health: Dict[str, object] = {}
    used, total = num("ram_used"), num("ram_total")
    if used is not None and total:
        health["mem_pct"] = _bucket(100 * used / total, prev.get("mem_pct"))
    used, total = num("root_used"), num("root_total")
    if used is not None and total:
        health["disk_pct"] = _bucket(100 * used / total, prev.get("disk_pct"))
    temp = num("board_temp")
    if temp is not None:
        health["temp_c"] = _bucket(temp, prev.get("temp_c"))
    return health


def read_health(
    root: str = "/", meminfo: str = "/proc/meminfo", thermal: str = "/sys/class/thermal/thermal_zone0/temp"
) -> Dict[str, object]:
    """Numbers for the controller card; every source is optional. Values are rounded so a snapshot does not change every minute."""
    health: Dict[str, object] = {}
    try:
        with open(meminfo, encoding="ascii") as fh:
            info = {
                line.split(":")[0]: int(line.split()[1])
                for line in fh
                if ":" in line and len(line.split()) > 1
            }
        if info.get("MemTotal"):
            health["mem_pct"] = 5 * round(100 * (1 - info["MemAvailable"] / info["MemTotal"]) / 5)
    except (OSError, ValueError, KeyError, IndexError):
        pass
    try:
        st = os.statvfs(root)
        if st.f_blocks:
            health["disk_pct"] = 5 * round(100 * (1 - st.f_bavail / st.f_blocks) / 5)
    except OSError:
        pass
    try:
        with open(thermal, encoding="ascii") as fh:
            health["temp_c"] = 5 * round(int(fh.read().strip()) / 1000 / 5)
    except (OSError, ValueError):
        pass
    return health
