"""
Device tree of the controller: collect from the local broker and files, send to the cloud.

A separate MQTT client collects the retained topics the tree needs (the main MQTT client of the agent
unsubscribes after its first message by design). A separate thread builds the tree and sends it with
``PUT device-tree/``: the whole snapshot, soon after a change (not more often than
``MIN_SEND_INTERVAL_S``) and once in ``RESEND_S`` or after a new broker session (the cloud heals itself).
Whether the controller is alive is known to the cloud from its other requests.
Nothing here may stop the main loop: every failure is logged and retried later.
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
from http import HTTPStatus as status
from typing import Callable, Optional

from wb.cloud_agent import tree as tree_mod
from wb.cloud_agent.handlers.curl import CloudNetworkError, CurlInterrupted, do_curl
from wb.cloud_agent.settings import AppSettings

ENDPOINT = "device-tree/"
MIN_SEND_INTERVAL_S = 10.0  # a change goes out at once, but whole snapshots at most this often
RESEND_S = 6 * 3600.0  # the unchanged tree is sent again this often
NOT_SUPPORTED_RETRY_S = 6 * 3600.0  # the cloud answered 404: it has no such endpoint yet
BACKOFF_START_S = 15.0
BACKOFF_MAX_S = 600.0
QUIET_S = 2.0  # the retained dump is over when nothing came for this long...
SETTLE_MAX_S = 10.0  # ...or this long after its first message, when errors keep coming
CURL_OPTS = [
    "--connect-timeout",
    "15",
    "--retry",
    "2",
    "--retry-delay",
    "5",
]  # do_curl's default may take 6 min
TICK_S = 2.0
CONFIG_PATH = "/etc/wb-mqtt-serial.conf"

META_TOPIC_RE = re.compile(r"^/devices/([^/]+)/meta$")
CONTROL_META_RE = re.compile(r"^/devices/([^/]+)/controls/([^/]+)/meta$")
MAX_CONTROLS_PER_DEVICE = 512
ERROR_TOPIC_RE = re.compile(r"^/devices/([^/]+)/(?:controls/[^/]+/)?meta/error$")
VALUE_TOPIC_RE = re.compile(r"^/devices/[^/]+/controls/[^/]+$")
ZIGBEE_AVAIL_RE = re.compile("^" + re.escape(tree_mod.ZIGBEE_BRIDGE_PREFIX) + r"/(.+)/availability$")
ZIGBEE_BRIDGE_DEVICES = tree_mod.ZIGBEE_BRIDGE_PREFIX + "/bridge/devices"
ZIGBEE_BRIDGE_STATE = tree_mod.ZIGBEE_BRIDGE_PREFIX + "/bridge/state"
VALUE_SUFFIXES = tuple(
    "/controls/" + name
    for name in (tree_mod.SERIAL_CONTROL, tree_mod.FW_CONTROL, tree_mod.SERIAL_CONTROL_ALT)
)
SUBSCRIPTIONS = (
    "/devices/+/meta",
    "/devices/+/meta/error",
    "/devices/+/controls/+/meta/error",
    "/devices/+/controls/+/meta",
    *("/devices/+" + suffix for suffix in VALUE_SUFFIXES),
    ZIGBEE_BRIDGE_DEVICES,
    ZIGBEE_BRIDGE_STATE,
    tree_mod.ZIGBEE_BRIDGE_PREFIX + "/+/availability",
    tree_mod.DM_STATE_TOPIC,
)


def _loads(payload: str):
    try:
        return json.loads(payload)
    except (ValueError, RecursionError):
        return None


def _zigbee_state(payload: str) -> Optional[str]:
    value = _loads(payload)  # "online" or {"state": "online"}
    if value is None:
        value = payload
    return value.get("state") if isinstance(value, dict) else value


def _relevant(topic: str) -> bool:
    if topic in (tree_mod.DM_STATE_TOPIC, ZIGBEE_BRIDGE_DEVICES, ZIGBEE_BRIDGE_STATE):
        return True
    if VALUE_TOPIC_RE.match(topic):
        return topic.endswith(VALUE_SUFFIXES)
    return any(r.match(topic) for r in (META_TOPIC_RE, CONTROL_META_RE, ERROR_TOPIC_RE, ZIGBEE_AVAIL_RE))


def _context_fields(retained: dict[str, str]) -> dict:
    """What the collectors need, parsed from the retained topics (hostile payloads are skipped)."""
    fields: dict = {"cache": {}, "errors": {}, "controls": {}, "seen": set(), "zigbee_available": {}}
    for topic, payload in retained.items():
        if (m := META_TOPIC_RE.match(topic)) is not None:
            fields["seen"].add(m.group(1))
        elif (m := CONTROL_META_RE.match(topic)) is not None:
            meta = _loads(payload)
            names = fields["controls"].setdefault(m.group(1), set())
            if isinstance(meta, dict) and meta.get("type") != "pushbutton":
                if len(names) < MAX_CONTROLS_PER_DEVICE:
                    names.add(m.group(2))
        elif (m := ERROR_TOPIC_RE.match(topic)) is not None:
            fields["errors"].setdefault(m.group(1), {})[topic] = payload
        elif topic == tree_mod.DM_STATE_TOPIC:
            fields["dm_devices"] = tree_mod.parse_dm_state(payload)
        elif topic == ZIGBEE_BRIDGE_DEVICES:
            devices = _loads(payload)
            fields["zigbee_devices"] = devices if isinstance(devices, list) else None
        elif topic == ZIGBEE_BRIDGE_STATE:
            fields["zigbee_bridge_online"] = _zigbee_state(payload) == "online"
        elif (m := ZIGBEE_AVAIL_RE.match(topic)) is not None:
            if m.group(1) != "bridge":
                fields["zigbee_available"][m.group(1)] = _zigbee_state(payload) == "online"
        else:
            fields["cache"][topic] = payload
    fields["controls"] = {d: names for d, names in fields["controls"].items() if names}
    return fields


class TreeCollector:  # pylint: disable=too-many-instance-attributes
    """What MQTT tells about the devices. ``note`` is called on the MQTT thread, ``build`` on the sender's."""

    def __init__(self, config_path: str = CONFIG_PATH, clock: Callable[[], float] = time.monotonic):
        self.config_path = config_path
        self.hwconf_path = tree_mod.HWCONF_PATH
        self.boards_dir = tree_mod.BOARDS_DIR
        self.model_path = tree_mod.MODEL_PATH
        self.fw_version_path = tree_mod.FW_VERSION_PATH
        self.template_dirs = tree_mod.TEMPLATE_DIRS
        self._clock = clock
        self._lock = threading.Lock()
        self._retained: dict[str, str] = {}  # topic -> payload, only the topics the tree needs
        self._dirty = True
        self.generation = 0  # grows with every new broker session
        self._first_message: Optional[float] = None
        self._last_message: Optional[float] = None
        self._settled = False  # latched: live values keep coming after the retained dump
        self._mtime: tuple = ()

    def reset(self) -> None:
        """A new broker session: retained topics come again; what was removed meanwhile must not linger."""
        with self._lock:
            self._retained.clear()
            self._dirty = True
            self.generation += 1
            self._first_message = self._last_message = None
            self._settled = False

    def note(self, topic: str, payload: str) -> None:
        with self._lock:
            self._last_message = self._clock()
            if self._first_message is None:
                self._first_message = self._last_message
            if not _relevant(topic) or self._retained.get(topic, "") == payload:
                return
            if payload:
                self._retained[topic] = payload
            else:
                del self._retained[topic]
            self._dirty = True

    def settled(self) -> bool:
        """Something came and then nothing for QUIET_S (or SETTLE_MAX_S passed): the retained dump is over."""
        with self._lock:
            if not self._settled and self._first_message is not None and self._last_message is not None:
                now = self._clock()
                self._settled = (
                    now - self._last_message >= QUIET_S or now - self._first_message >= SETTLE_MAX_S
                )
            return self._settled

    def dirty(self) -> bool:
        """Something changed since the last ``build``: a message, or one of the config files."""
        mtime = self._files_mtime()
        with self._lock:
            return self._dirty or mtime != self._mtime

    def _files_mtime(self) -> tuple:
        out = []
        for path in (self.config_path, self.hwconf_path):
            try:
                out.append(os.stat(path).st_mtime)
            except OSError:
                out.append(None)
        return tuple(out)

    def build(self) -> dict:
        """Snapshot message ``{h, v, nodes}``; raises when the tree does not validate."""
        mtime = self._files_mtime()
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                config_text = fh.read()
        except (OSError, ValueError):  # ValueError: not UTF-8
            config_text = ""
        with self._lock:
            self._dirty = False
            self._mtime = mtime
            retained = dict(self._retained)
        ctx = tree_mod.Context(config_text=config_text, **_context_fields(retained))
        ctx.hwconf = tree_mod.read_hwconf(self.hwconf_path)
        ctx.slot_titles = tree_mod.read_slot_titles(self.boards_dir)
        ctx.model = tree_mod.read_model(self.model_path)
        ctx.fw = tree_mod.read_fw_version(self.fw_version_path)
        ctx.template_ids = tree_mod.read_template_ids(
            tree_mod.config_device_types(config_text), self.template_dirs
        )
        try:
            nodes = tree_mod.build_tree(ctx)
            tree_mod.validate(nodes)
        except Exception:
            with self._lock:  # the change is not lost: it is built again after the next interval
                self._dirty = True
            raise
        return tree_mod.tree_message(nodes)


class TreeSender:  # pylint: disable=too-many-instance-attributes
    """Decides when to send and what; ``step`` does one pass and returns, so tests need no threads."""

    def __init__(
        self,
        settings: AppSettings,
        collector: TreeCollector,
        send: Callable = do_curl,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.collector = collector
        self._send = send
        self._clock = clock
        self._message: Optional[dict] = None
        self._sent_hash: Optional[str] = None
        self._sent_at: Optional[float] = None
        self._built_at: Optional[float] = None
        self._generation = collector.generation
        self._blocked_until = 0.0
        self._backoff = BACKOFF_START_S
        self._logged_unsupported = False

    def step(self) -> None:
        now = self._clock()
        if now < self._blocked_until or not self.collector.settled():
            return
        try:
            self._rebuild(now)
            self._deliver(now)
        except (CloudNetworkError, CurlInterrupted, subprocess.TimeoutExpired) as exc:
            self._fail(now, "cloud is unreachable (%s)" % exc)
        except Exception as exc:  # pylint:disable=broad-exception-caught
            self._fail(now, "%s" % exc)

    def _rebuild(self, now: float) -> None:
        if self._message is None or self._generation != self.collector.generation:
            self._build(now)  # a new broker session: the old snapshot is stale
            return
        spaced = self._built_at is None or now - self._built_at >= MIN_SEND_INTERVAL_S
        if spaced and self.collector.dirty():
            self._build(now)

    def _build(self, now: float) -> None:
        """A failed build is not a network failure: no backoff, the last good snapshot stays."""
        try:
            self._message = self.collector.build()
            self._built_at = now
        except Exception as exc:  # pylint:disable=broad-exception-caught
            logging.warning("device tree not built: %s; retry in %d s", exc, MIN_SEND_INTERVAL_S)
            self._blocked_until = now + MIN_SEND_INTERVAL_S

    def _deliver(self, now: float) -> None:
        message = self._message
        if message is None:
            return
        if self._generation != self.collector.generation:  # a new broker session: tell the cloud again
            self._generation = self.collector.generation
            self._sent_hash = None
        if message["h"] != self._sent_hash or self._sent_at is None or now - self._sent_at >= RESEND_S:
            self._put_full(now, message)

    def _put_full(self, now: float, message: dict) -> None:
        _data, code = self._send(
            self.settings,
            method="put",
            endpoint=ENDPOINT,
            params=message,
            compress_request_body=True,
            retry_opts=CURL_OPTS,
        )
        if code == status.OK:
            self._sent_hash = message["h"]
            self._sent_at = now
            self._backoff = BACKOFF_START_S
            self._logged_unsupported = False
        else:
            self._rejected(now, code)

    def _rejected(self, now: float, code: int) -> None:
        if code == status.NOT_FOUND:  # an older cloud: not an error, ask again rarely
            if not self._logged_unsupported:
                logging.info("device tree: the cloud has no %s, will try again later", ENDPOINT)
                self._logged_unsupported = True
            self._blocked_until = now + NOT_SUPPORTED_RETRY_S
            self._sent_hash = None
            self._sent_at = None
            return
        self._fail(now, "the cloud answered %s" % code)

    def _fail(self, now: float, reason: str) -> None:
        logging.warning("device tree not sent: %s; retry in %d s", reason, self._backoff)
        self._blocked_until = now + self._backoff
        self._backoff = min(self._backoff * 2, BACKOFF_MAX_S)


def start_tree_service(
    settings: AppSettings, stop_requested: threading.Event, config_path: str = CONFIG_PATH
) -> list[threading.Thread]:
    """Start the MQTT collector and the sender thread; failures only log. Returns the started threads."""
    # pylint:disable=import-outside-toplevel  # not needed (and not loaded) by the provider commands
    from wb_common.mqtt_client import MQTTClient

    collector = TreeCollector(config_path)
    sender = TreeSender(settings, collector)
    try:
        client = MQTTClient(f"wb-cloud-agent-tree@{settings.provider_name}", settings.broker_url)
        client.on_connect = _make_on_connect(collector)
        client.on_message = lambda _cl, _ud, msg: collector.note(
            msg.topic, msg.payload.decode("utf-8", "replace")
        )
        client.start(retry_first_connection=True)
    except Exception as exc:  # pylint:disable=broad-exception-caught
        logging.warning("device tree is off, no MQTT: %s", exc)
        return []

    def run():
        while not stop_requested.wait(TICK_S):
            sender.step()
        client.stop()

    thread = threading.Thread(target=run, name="device-tree", daemon=True)
    thread.start()
    return [thread]


def _make_on_connect(collector: TreeCollector):
    def on_connect(client, _userdata, _flags, reason_code, *_):
        if reason_code != 0:
            logging.warning("device tree: broker connect failed (%s)", reason_code)
            return
        collector.reset()
        for sub in SUBSCRIPTIONS:
            client.subscribe(sub, qos=1)

    return on_connect
