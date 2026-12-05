"""
Links between controllers through the cloud (Q13.8).

Source side: the cloud sends `link_sources` (the controls to publish); the agent watches them in the local
MQTT broker, sends changes with PUT link-values/ (at most once a second per link, the newest value always wins)
and a heartbeat every LINK_HEARTBEAT_S. Destination side: `link_values` creates the virtual device
`cloud-link-<slug>` (the name comes from the cloud) with the last value in a control that looks like the source
one (type, units, min, max); on links with `allowCommand` a write to `value/on` goes back with
POST link-command/, otherwise the control is read-only. `value/meta/error` is `r` while the status is not `ok`.

Loops: a control of a device named `cloud-link*` is never published and never written by a command, so a value
cannot travel through two links in a row.
"""

import json
import re
import logging
import threading
import time
from datetime import datetime, timezone

from wb.cloud_agent.handlers.curl import do_curl
from wb.cloud_agent.mqtt import MQTTCloudAgent
from wb.cloud_agent.settings import AppSettings

LINK_DEVICE_PREFIX = (
    "cloud-link"  # the destination devices `cloud-link-<slug>` and the source device `cloud-link-out`
)
META_KEYS = ("type", "units", "min", "max", "precision")  # what of the source control meta is copied
LINK_TYPES = {"switch", "value", "text", "range", "pushbutton", "temperature", "rel_humidity"}
SOURCE_DEVICE = "cloud-link-out"
LINK_MIN_INTERVAL_S = 1.0  # per link, towards the cloud
LINK_HEARTBEAT_S = 60.0
MAX_SOURCE_LINKS = 10
SLUG_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?")
MAX_VALUE_BYTES = 8 * 1024
COMMAND_MIN_INTERVAL_S = 1.25  # the cloud lets 1 command/s per link in: keep a margin
CLOUD_OFFLINE_AFTER_S = (
    50.0  # no answer to `events/` for this long: the values on the destinations are not fresh
)
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 30.0


def is_link_device(device: str) -> bool:
    return device.startswith(LINK_DEVICE_PREFIX)


def _topic(device: str, control: str) -> str:
    return f"/devices/{device}/controls/{control}"


class LinkManager:  # pylint: disable=too-many-instance-attributes  # the state of both ends of the links
    def __init__(self, settings: AppSettings, mqtt: MQTTCloudAgent, clock=time.monotonic):
        self.settings = settings
        self.mqtt = mqtt
        self.clock = clock
        self._lock = threading.RLock()
        self.sources: dict[str, dict] = {}  # link id -> {device, control, value, sent_at, dirty, enabled}
        self._cloud_failed = False
        self.destinations: dict[str, dict] = {}  # link id -> last payload item
        self.dst_enabled: dict[str, bool] = {}
        self.dst_device: dict[str, str] = {}  # link id -> device name on this controller
        self.dst_command: dict[str, bool] = {}  # link id -> `value/on` is subscribed
        self.src_enabled: dict[str, bool] = {}
        self._command_at: dict[str, float] = {}
        self._command_pending: dict[str, str] = {}  # link id -> the last command waiting for the interval
        self._worker = None
        self.cloud_offline = False
        self._cloud_ok_at = clock()  # the last answer of the cloud (the start counts as one)
        self._backoff = 0.0  # the pause before the next PUT after errors
        self._next_put_at = 0.0
        mqtt.on_connected = self.republish

    # ---- source side -------------------------------------------------------------------------

    def set_sources(self, items: list[dict]) -> None:
        """The full list of links this controller publishes (the event overwrites the previous one)."""
        wanted = {}
        used_names = set()
        enabled_in = {}  # the cloud keeps the switch: a restarted agent starts from it
        for item in items:
            device, control = str(item.get("device", "")), str(item.get("control", ""))
            if is_link_device(device):
                logging.warning(
                    "Link %s: a cloud-link device is not published (loop protection)", item.get("id")
                )
                continue
            if "/" in device or "/" in control or not device or not control or "#" in device + control:
                logging.warning("Link %s: invalid device or control name", item.get("id"))
                continue
            if len(wanted) >= MAX_SOURCE_LINKS:
                logging.warning("More than %d outgoing links: the rest is ignored", MAX_SOURCE_LINKS)
                break
            link_id = str(item["id"])
            out = str(item.get("slug") or "")
            if not SLUG_RE.fullmatch(out) or out in used_names:
                # an old cloud or two links of this controller with the same slug: the id is a valid name too
                out = f"{out}-{link_id[:8]}" if SLUG_RE.fullmatch(out) else link_id
            used_names.add(out)
            wanted[link_id] = (device, control, out)
            enabled_in[str(item["id"])] = item.get("enabled") is not False
        with self._lock:
            for link_id in set(self.sources) - set(wanted):
                self._drop_source(link_id)
            for link_id, (device, control, out) in wanted.items():
                known = self.sources.get(link_id)
                if known and (known["device"], known["control"], known["out"]) == (device, control, out):
                    continue
                if known:
                    self._drop_source(link_id)
                self._add_source(link_id, device, control, out, enabled_in[link_id])

    def _add_source(self, link_id: str, device: str, control: str, out: str, enabled: bool = True) -> None:
        self.sources[link_id] = {
            "device": device,
            "control": control,
            "out": out,
            "value": None,
            "sent_at": None,
            "dirty": False,
            "meta": None,
        }
        self.src_enabled.setdefault(link_id, enabled)
        self.mqtt.subscribe_topic(
            _topic(device, control) + "/meta", lambda _t, payload, i=link_id: self._on_source_meta(i, payload)
        )
        self.mqtt.subscribe_topic(
            _topic(device, control), lambda _t, payload, i=link_id: self._on_source(i, payload)
        )
        self.mqtt.subscribe_topic(
            _topic(SOURCE_DEVICE, f"{out}-enabled") + "/on",
            lambda _t, payload, i=link_id: self._on_src_enabled(i, payload),
        )
        self._publish_source_state(link_id)

    def _drop_source(self, link_id: str) -> None:
        source = self.sources.pop(link_id, None)
        if source is None:
            return
        self.mqtt.unsubscribe_topic(_topic(source["device"], source["control"]))
        self.mqtt.unsubscribe_topic(_topic(source["device"], source["control"]) + "/meta")
        out = source["out"]
        self.mqtt.unsubscribe_topic(_topic(SOURCE_DEVICE, f"{out}-enabled") + "/on")
        for control in (out, f"{out}-enabled"):
            self.mqtt.publish_raw(_topic(SOURCE_DEVICE, control) + "/meta", "")
            self.mqtt.publish_raw(_topic(SOURCE_DEVICE, control), "")
        self.src_enabled.pop(link_id, None)

    def _on_source(self, link_id: str, payload: str) -> None:
        with self._lock:
            source = self.sources.get(link_id)
            if source is None:
                return
            if len(payload.encode("utf-8")) > MAX_VALUE_BYTES:
                logging.warning("Link %s: the value is too large, not published", link_id)
                return
            if payload != source["value"]:
                source["value"] = payload
                source["dirty"] = True

    def _on_source_meta(self, link_id: str, payload: str) -> None:
        """The meta of the source control: the destination shows the same kind of control."""
        try:
            raw = json.loads(payload) if payload else {}
        except ValueError:
            return
        if not isinstance(raw, dict):
            return
        meta = {
            key: raw[key] for key in META_KEYS if key in raw and not isinstance(raw[key], (bool, list, dict))
        }
        if "type" in meta and meta["type"] not in LINK_TYPES:
            del meta["type"]
        with self._lock:
            source = self.sources.get(link_id)
            if source is None or source["meta"] == meta:
                return
            source["meta"] = meta
            source["dirty"] = True

    def _on_src_enabled(self, link_id: str, payload: str) -> None:
        enabled = payload.strip() == "1"
        with self._lock:
            if link_id not in self.sources:
                return
            self.src_enabled[link_id] = enabled
            if enabled:
                self.sources[link_id][
                    "dirty"
                ] = True  # the current value goes out at once, not after the heartbeat
            self._publish_source_state(link_id)
        self._put_state(link_id, enabled)

    def _publish_source_state(self, link_id: str) -> None:
        enabled = self.src_enabled.get(link_id, True)
        source = self.sources.get(link_id)
        if source is None:
            return
        self.mqtt.publish_raw(
            f"/devices/{SOURCE_DEVICE}/meta/name",
            json.dumps({"en": "Cloud links (out)", "ru": "Связи через облако (исходящие)"}),
        )
        self.mqtt.publish_raw(f"/devices/{SOURCE_DEVICE}/meta/driver", "wb-cloud-agent")
        title = f"{source['device']}/{source['control']}"
        out = source["out"]
        self.mqtt.publish_raw(
            _topic(SOURCE_DEVICE, out) + "/meta",
            json.dumps({"type": "text", "readonly": True, "title": {"en": title, "ru": title}}),
        )
        self.mqtt.publish_raw(_topic(SOURCE_DEVICE, out), "publishing" if enabled else "paused")
        self.mqtt.publish_raw(
            _topic(SOURCE_DEVICE, f"{out}-enabled") + "/meta",
            json.dumps({"type": "switch", "title": {"en": f"Publish {title}", "ru": f"Передавать {title}"}}),
        )
        self.mqtt.publish_raw(_topic(SOURCE_DEVICE, f"{out}-enabled"), "1" if enabled else "0")

    def flush(self) -> int:
        """Send changed values (and heartbeats) to the cloud; returns the number of values sent."""
        now = self.clock()
        if now < self._next_put_at:  # backing off after errors
            return 0
        batch, sent_ids = [], []
        with self._lock:
            for link_id, source in self.sources.items():
                if not self.src_enabled.get(link_id, True) or source["value"] is None:
                    continue
                age = None if source["sent_at"] is None else now - source["sent_at"]
                due = source["dirty"] and (age is None or age >= LINK_MIN_INTERVAL_S)
                heartbeat = age is not None and age >= LINK_HEARTBEAT_S
                if due or heartbeat or (age is None):
                    entry = {
                        "link": link_id,
                        "value": source["value"],
                        "ts": datetime.now(timezone.utc).isoformat(),
                    }
                    if source["meta"] is not None:
                        entry["meta"] = source["meta"]
                    batch.append(entry)
                    sent_ids.append(link_id)
        if not batch:
            return 0
        try:
            _data, http_status = do_curl(
                self.settings, method="put", endpoint="link-values/", params={"values": batch}
            )
            if http_status != 200:
                raise ValueError(f"link-values: status {http_status}")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # dirty stays set: the newest value is sent on the next round
            logging.warning("Cannot send link values: %s", exc)
            self._set_source_error(sent_ids, True)
            self._backoff = min(max(self._backoff * 2, BACKOFF_MIN_S), BACKOFF_MAX_S)
            self._next_put_at = now + self._backoff
            return 0
        self._backoff = 0.0
        self._next_put_at = 0.0
        with self._lock:
            for link_id in sent_ids:
                source = self.sources.get(link_id)
                if source is not None:
                    source["sent_at"] = now
                    # a value that changed while the request ran stays dirty: compare with what was sent
                    sent = next(b for b in batch if b["link"] == link_id)
                    source["dirty"] = source["value"] != sent["value"] or source["meta"] != sent.get("meta")
        self._set_source_error(sent_ids, False)
        return len(batch)

    def _set_source_error(self, link_ids: list[str], error: bool) -> None:
        for link_id in link_ids:
            if link_id in self.sources:
                enabled = self.src_enabled.get(link_id, True)
                state = "error" if error else ("publishing" if enabled else "paused")
                self.mqtt.publish_raw(_topic(SOURCE_DEVICE, self.sources[link_id]["out"]), state)

    def note_cloud(self, ok: bool) -> None:
        """The result of the last `events/` request: after CLOUD_OFFLINE_AFTER_S without an answer the
        destinations get `cloud_offline` and `meta/error`, the first answer takes them back."""
        with self._lock:
            now = self.clock()
            if ok:
                self._cloud_ok_at = now
                if self._cloud_failed:
                    # the cloud is back: whatever changed while it was away goes out at once, not at the heartbeat
                    for source in self.sources.values():
                        source["dirty"] = True
            self._cloud_failed = not ok
            offline = not ok and now - self._cloud_ok_at > CLOUD_OFFLINE_AFTER_S
            if offline == self.cloud_offline:
                return
            self.cloud_offline = offline
            for link_id in self.destinations:
                self._publish_destination(link_id)

    def _put_state(self, link_id: str, enabled: bool) -> None:
        try:
            do_curl(
                self.settings,
                method="put",
                endpoint="link-state/",
                params={"links": [{"link": link_id, "enabled": enabled}]},
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("Cannot send link state: %s", exc)

    def run(self, stop_requested: threading.Event) -> None:
        """The loop of the sending thread: values change quickly, the cloud is asked at most once a second."""
        while not stop_requested.wait(0.5):
            try:
                self.flush()
            except Exception:  # pylint: disable=broad-exception-caught
                logging.exception("Link flush failed")

    def ensure_worker(self, stop_requested: threading.Event) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self.run, args=(stop_requested,), daemon=True)
            self._worker.start()

    def apply_command(self, item: dict) -> bool:
        """A command from the destination: write the value into the source control (not into cloud-link*)."""
        device, control, link_id = (
            str(item.get("device", "")),
            str(item.get("control", "")),
            str(item.get("link")),
        )
        with self._lock:
            source = self.sources.get(link_id)
            if source is None or (source["device"], source["control"]) != (device, control):
                logging.warning("Command for an unknown link %s ignored", link_id)
                return False
            if not self.src_enabled.get(link_id, True):
                return False
        if is_link_device(device):
            return False
        value = str(item.get("value", ""))
        if len(value.encode("utf-8")) > MAX_VALUE_BYTES:
            return False
        self.mqtt.publish_raw(_topic(device, control) + "/on", value, retain=False)
        return True

    # ---- destination side --------------------------------------------------------------------

    @staticmethod
    def _device_name(item: dict) -> str:
        name = str(item.get("device") or "")
        if not name.startswith(LINK_DEVICE_PREFIX + "-") or "/" in name or "#" in name or "+" in name:
            return f"{LINK_DEVICE_PREFIX}-{item['id']}"  # an old cloud: the id is a valid name too
        return name

    def set_destinations(self, items: list[dict]) -> None:
        """The full state of the incoming links: devices appear, update and disappear with it."""
        wanted = {str(item["id"]): item for item in items}
        with self._lock:
            for link_id in set(self.destinations) - set(wanted):
                self._remove_destination(link_id)
            for link_id, item in wanted.items():
                device = self._device_name(item)
                if link_id in self.destinations and self.dst_device[link_id] != device:
                    self._remove_destination(link_id)  # the slug has changed: the old device goes away
                if link_id not in self.destinations:
                    self.dst_enabled.setdefault(link_id, item.get("enabled") is not False)
                    self.dst_device[link_id] = device
                    self.mqtt.subscribe_topic(
                        _topic(device, "enabled") + "/on", lambda _t, p, i=link_id: self._on_dst_enabled(i, p)
                    )
                self.destinations[link_id] = item
                self._sync_command_subscription(link_id)
                self._publish_destination(link_id)

    def _sync_command_subscription(self, link_id: str) -> None:
        """A write to `value/on` is a command only while the cloud allows commands on this link."""
        device = self.dst_device[link_id]
        allowed = bool(self.destinations[link_id].get("allowCommand"))
        if allowed and not self.dst_command.get(link_id):
            self.mqtt.subscribe_topic(
                _topic(device, "value") + "/on", lambda _t, p, i=link_id: self._on_command(i, p)
            )
        elif not allowed and self.dst_command.get(link_id):
            self.mqtt.unsubscribe_topic(_topic(device, "value") + "/on")
        self.dst_command[link_id] = allowed

    def _remove_destination(self, link_id: str) -> None:
        device = self.dst_device.pop(link_id, f"{LINK_DEVICE_PREFIX}-{link_id}")
        self.destinations.pop(link_id, None)
        self.dst_enabled.pop(link_id, None)
        self._command_at.pop(link_id, None)
        self._command_pending.pop(link_id, None)
        if self.dst_command.pop(link_id, False):
            self.mqtt.unsubscribe_topic(_topic(device, "value") + "/on")
        self.mqtt.unsubscribe_topic(_topic(device, "enabled") + "/on")
        self.mqtt.publish_raw(_topic(device, "value") + "/meta/error", "")
        for control in ("value", "link_status", "source_ts", "enabled"):
            self.mqtt.publish_raw(_topic(device, control) + "/meta", "")
            self.mqtt.publish_raw(_topic(device, control), "")
        self.mqtt.publish_raw(f"/devices/{device}/meta/name", "")
        self.mqtt.publish_raw(f"/devices/{device}/meta/driver", "")

    def _publish_destination(self, link_id: str) -> None:
        item = self.destinations[link_id]
        device = self.dst_device[link_id]
        enabled = self.dst_enabled.get(link_id, True)
        status = item.get("status") or "stale"
        if self.cloud_offline:
            status = "cloud_offline"
        if not enabled:
            status = "disabled"
        title = str(item.get("name") or "") or f"{item.get('device', '')}/{item.get('control', '')}"
        publish = self.mqtt.publish_raw
        publish(f"/devices/{device}/meta/name", json.dumps({"en": f"Link {title}", "ru": f"Связь {title}"}))
        publish(f"/devices/{device}/meta/driver", "wb-cloud-agent")
        readonly = {"type": "text", "readonly": True}
        source_meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        value_meta = {"type": "text", **{k: v for k, v in source_meta.items() if k in META_KEYS}}
        value_meta.update({"readonly": not item.get("allowCommand"), "order": 1})
        value_meta["title"] = {"en": "Value", "ru": "Значение"}
        publish(_topic(device, "value") + "/meta", json.dumps(value_meta))
        publish(
            _topic(device, "link_status") + "/meta",
            json.dumps({**readonly, "order": 2, "title": {"en": "Status", "ru": "Состояние"}}),
        )
        publish(
            _topic(device, "source_ts") + "/meta",
            json.dumps({**readonly, "order": 3, "title": {"en": "Source time", "ru": "Время источника"}}),
        )
        publish(
            _topic(device, "enabled") + "/meta",
            json.dumps({"type": "switch", "order": 5, "title": {"en": "Enabled", "ru": "Включена"}}),
        )
        publish(_topic(device, "link_status"), status)
        publish(_topic(device, "value") + "/meta/error", "" if status == "ok" else "r")
        publish(_topic(device, "enabled"), "1" if enabled else "0")
        if enabled and item.get("value") is not None:
            publish(_topic(device, "value"), str(item["value"]))
            publish(_topic(device, "source_ts"), str(item.get("sourceTs") or ""))

    def _on_dst_enabled(self, link_id: str, payload: str) -> None:
        enabled = payload.strip() == "1"
        with self._lock:
            if link_id not in self.destinations:
                return
            self.dst_enabled[link_id] = enabled
            self._publish_destination(link_id)
        self._put_state(link_id, enabled)

    def _on_command(self, link_id: str, payload: str) -> None:
        """A write to `value/on`: sent to the source through the cloud, at most once a second per link.

        A command over the limit is not lost: the last one waits and goes out when the interval passes
        (a slider ends in the last position). A pushbutton is an action: the extra press is dropped.
        """
        now = self.clock()
        if len(payload.encode("utf-8")) > MAX_VALUE_BYTES:
            return
        with self._lock:
            item = self.destinations.get(link_id)
            if item is None or not self.dst_enabled.get(link_id, True) or not item.get("allowCommand"):
                return
            last = self._command_at.get(link_id)
            if last is not None and now - last < COMMAND_MIN_INTERVAL_S:
                if (item.get("meta") or {}).get("type") == "pushbutton":
                    logging.warning("Link %s: commands are too frequent, ignored", link_id)
                    return
                first_wait = link_id not in self._command_pending
                self._command_pending[link_id] = payload
                if first_wait:
                    timer = threading.Timer(
                        COMMAND_MIN_INTERVAL_S - (now - last), self._send_pending, (link_id,)
                    )
                    timer.daemon = True
                    timer.start()
                return
            self._command_at[link_id] = now
            self._command_pending.pop(link_id, None)
        threading.Thread(target=self._post_command, args=(link_id, payload), daemon=True).start()

    def _send_pending(self, link_id: str) -> None:
        with self._lock:
            payload = self._command_pending.pop(link_id, None)
            item = self.destinations.get(link_id)
            if payload is None or item is None or not self.dst_enabled.get(link_id, True):
                return
            if not item.get("allowCommand"):
                return
            self._command_at[link_id] = self.clock()
        self._post_command(link_id, payload)

    def _post_command(self, link_id: str, payload: str) -> None:
        try:
            _data, http_status = do_curl(
                self.settings,
                method="post",
                endpoint="link-command/",
                params={"link": link_id, "value": payload},
            )
            if http_status != 204:
                logging.warning("Link %s: the cloud refused the command (status %s)", link_id, http_status)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("Link %s: cannot send the command: %s", link_id, exc)

    # ---- reconnect ---------------------------------------------------------------------------

    def republish(self) -> None:
        """The broker connected again: its retained state may be gone, write the devices once more."""
        with self._lock:
            for link_id in self.sources:
                self._publish_source_state(link_id)
            for link_id in self.destinations:
                self._publish_destination(link_id)


def get_manager(settings: AppSettings, mqtt: MQTTCloudAgent) -> LinkManager:
    manager = getattr(mqtt, "link_manager", None)
    if manager is None:
        manager = LinkManager(settings, mqtt)
        mqtt.link_manager = manager
    return manager


def update_link_sources(settings: AppSettings, payload: dict, mqtt: MQTTCloudAgent) -> None:
    get_manager(settings, mqtt).set_sources(payload.get("links", []))


def update_link_values(settings: AppSettings, payload: dict, mqtt: MQTTCloudAgent) -> None:
    get_manager(settings, mqtt).set_destinations(payload.get("links", []))


def apply_link_cmd(settings: AppSettings, payload: dict, mqtt: MQTTCloudAgent) -> None:
    get_manager(settings, mqtt).apply_command(payload)
