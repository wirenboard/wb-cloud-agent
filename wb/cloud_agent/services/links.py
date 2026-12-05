"""
Links between controllers through the cloud (Q13.8).

Source side: the cloud sends `link_sources` (the controls to publish); the agent watches them in the local
MQTT broker, sends changes with PUT link-values/ (at most once a second per link, the newest value always wins)
and a heartbeat every LINK_HEARTBEAT_S. Destination side: `link_values` creates the virtual device
`cloud-link-<id>` with the last value and the status; a write to its `command` control goes back with
POST link-command/ (the cloud allows it only on links with `allow_command`).

Loops: a control of a device named `cloud-link*` is never published and never written by a command, so a value
cannot travel through two links in a row.
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone

from wb.cloud_agent.handlers.curl import do_curl
from wb.cloud_agent.mqtt import MQTTCloudAgent
from wb.cloud_agent.settings import AppSettings

LINK_DEVICE_PREFIX = (
    "cloud-link"  # the destination devices `cloud-link-<id>` and the source device `cloud-link-out`
)
SOURCE_DEVICE = "cloud-link-out"
LINK_MIN_INTERVAL_S = 1.0  # per link, towards the cloud
LINK_HEARTBEAT_S = 60.0
MAX_SOURCE_LINKS = 10
MAX_VALUE_BYTES = 8 * 1024
COMMAND_MIN_INTERVAL_S = 1.0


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
        self.destinations: dict[str, dict] = {}  # link id -> last payload item
        self.dst_enabled: dict[str, bool] = {}
        self.src_enabled: dict[str, bool] = {}
        self._command_at: dict[str, float] = {}
        self._worker = None
        mqtt.on_connected = self.republish

    # ---- source side -------------------------------------------------------------------------

    def set_sources(self, items: list[dict]) -> None:
        """The full list of links this controller publishes (the event overwrites the previous one)."""
        wanted = {}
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
            wanted[str(item["id"])] = (device, control)
        with self._lock:
            for link_id in set(self.sources) - set(wanted):
                self._drop_source(link_id)
            for link_id, (device, control) in wanted.items():
                known = self.sources.get(link_id)
                if known and (known["device"], known["control"]) == (device, control):
                    continue
                if known:
                    self._drop_source(link_id)
                self._add_source(link_id, device, control)

    def _add_source(self, link_id: str, device: str, control: str) -> None:
        self.sources[link_id] = {
            "device": device,
            "control": control,
            "value": None,
            "sent_at": None,
            "dirty": False,
        }
        self.src_enabled.setdefault(link_id, True)
        self.mqtt.subscribe_topic(
            _topic(device, control), lambda _t, payload, i=link_id: self._on_source(i, payload)
        )
        self.mqtt.subscribe_topic(
            _topic(SOURCE_DEVICE, f"{link_id}-enabled") + "/on",
            lambda _t, payload, i=link_id: self._on_src_enabled(i, payload),
        )
        self._publish_source_state(link_id)

    def _drop_source(self, link_id: str) -> None:
        source = self.sources.pop(link_id, None)
        if source is None:
            return
        self.mqtt.unsubscribe_topic(_topic(source["device"], source["control"]))
        self.mqtt.unsubscribe_topic(_topic(SOURCE_DEVICE, f"{link_id}-enabled") + "/on")
        for control in (link_id, f"{link_id}-enabled"):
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

    def _on_src_enabled(self, link_id: str, payload: str) -> None:
        enabled = payload.strip() == "1"
        with self._lock:
            if link_id not in self.sources:
                return
            self.src_enabled[link_id] = enabled
            self._publish_source_state(link_id)
        self._put_state(link_id, enabled)

    def _publish_source_state(self, link_id: str) -> None:
        enabled = self.src_enabled.get(link_id, True)
        source = self.sources.get(link_id)
        if source is None:
            return
        self.mqtt.publish_raw(f"/devices/{SOURCE_DEVICE}/meta/name", json.dumps({"en": "Cloud links (out)"}))
        self.mqtt.publish_raw(f"/devices/{SOURCE_DEVICE}/meta/driver", "wb-cloud-agent")
        title = f"{source['device']}/{source['control']}"
        self.mqtt.publish_raw(
            _topic(SOURCE_DEVICE, link_id) + "/meta",
            json.dumps({"type": "text", "readonly": True, "title": {"en": title}}),
        )
        self.mqtt.publish_raw(_topic(SOURCE_DEVICE, link_id), "publishing" if enabled else "paused")
        self.mqtt.publish_raw(
            _topic(SOURCE_DEVICE, f"{link_id}-enabled") + "/meta",
            json.dumps({"type": "switch", "title": {"en": f"Publish {title}"}}),
        )
        self.mqtt.publish_raw(_topic(SOURCE_DEVICE, f"{link_id}-enabled"), "1" if enabled else "0")

    def flush(self) -> int:
        """Send changed values (and heartbeats) to the cloud; returns the number of values sent."""
        now = self.clock()
        batch, sent_ids = [], []
        with self._lock:
            for link_id, source in self.sources.items():
                if not self.src_enabled.get(link_id, True) or source["value"] is None:
                    continue
                age = None if source["sent_at"] is None else now - source["sent_at"]
                due = source["dirty"] and (age is None or age >= LINK_MIN_INTERVAL_S)
                heartbeat = age is not None and age >= LINK_HEARTBEAT_S
                if due or heartbeat or (age is None):
                    batch.append(
                        {
                            "link": link_id,
                            "value": source["value"],
                            "ts": datetime.now(timezone.utc).isoformat(),
                        }
                    )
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
            return 0
        with self._lock:
            for link_id in sent_ids:
                source = self.sources.get(link_id)
                if source is not None:
                    source["sent_at"] = now
                    # a value that changed while the request ran stays dirty: compare with what was sent
                    source["dirty"] = source["value"] != next(
                        b["value"] for b in batch if b["link"] == link_id
                    )
        self._set_source_error(sent_ids, False)
        return len(batch)

    def _set_source_error(self, link_ids: list[str], error: bool) -> None:
        for link_id in link_ids:
            if link_id in self.sources:
                enabled = self.src_enabled.get(link_id, True)
                state = "error" if error else ("publishing" if enabled else "paused")
                self.mqtt.publish_raw(_topic(SOURCE_DEVICE, link_id), state)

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

    def set_destinations(self, items: list[dict]) -> None:
        """The full state of the incoming links: devices appear, update and disappear with it."""
        wanted = {str(item["id"]): item for item in items}
        with self._lock:
            for link_id in set(self.destinations) - set(wanted):
                self._remove_destination(link_id)
            for link_id, item in wanted.items():
                if link_id not in self.destinations:
                    self.dst_enabled.setdefault(link_id, True)
                    device = f"{LINK_DEVICE_PREFIX}-{link_id}"
                    self.mqtt.subscribe_topic(
                        _topic(device, "command") + "/on", lambda _t, p, i=link_id: self._on_command(i, p)
                    )
                    self.mqtt.subscribe_topic(
                        _topic(device, "enabled") + "/on", lambda _t, p, i=link_id: self._on_dst_enabled(i, p)
                    )
                self.destinations[link_id] = item
                self._publish_destination(link_id)

    def _remove_destination(self, link_id: str) -> None:
        device = f"{LINK_DEVICE_PREFIX}-{link_id}"
        self.destinations.pop(link_id, None)
        self.dst_enabled.pop(link_id, None)
        self._command_at.pop(link_id, None)
        self.mqtt.unsubscribe_topic(_topic(device, "command") + "/on")
        self.mqtt.unsubscribe_topic(_topic(device, "enabled") + "/on")
        for control in ("value", "link_status", "source_ts", "command", "enabled"):
            self.mqtt.publish_raw(_topic(device, control) + "/meta", "")
            self.mqtt.publish_raw(_topic(device, control), "")
        self.mqtt.publish_raw(f"/devices/{device}/meta/name", "")
        self.mqtt.publish_raw(f"/devices/{device}/meta/driver", "")

    def _publish_destination(self, link_id: str) -> None:
        item = self.destinations[link_id]
        device = f"{LINK_DEVICE_PREFIX}-{link_id}"
        enabled = self.dst_enabled.get(link_id, True)
        status = item.get("status") or "stale"
        if not enabled:
            status = "disabled"
        title = f"{item.get('device', '')}/{item.get('control', '')}"
        publish = self.mqtt.publish_raw
        publish(f"/devices/{device}/meta/name", json.dumps({"en": f"Link {title}"}))
        publish(f"/devices/{device}/meta/driver", "wb-cloud-agent")
        readonly = {"type": "text", "readonly": True}
        publish(
            _topic(device, "value") + "/meta", json.dumps({**readonly, "order": 1, "title": {"en": "Value"}})
        )
        publish(
            _topic(device, "link_status") + "/meta",
            json.dumps({**readonly, "order": 2, "title": {"en": "Status"}}),
        )
        publish(
            _topic(device, "source_ts") + "/meta",
            json.dumps({**readonly, "order": 3, "title": {"en": "Source time"}}),
        )
        publish(
            _topic(device, "command") + "/meta",
            json.dumps({"type": "text", "order": 4, "title": {"en": "Command to source"}}),
        )
        publish(
            _topic(device, "enabled") + "/meta",
            json.dumps({"type": "switch", "order": 5, "title": {"en": "Enabled"}}),
        )
        publish(_topic(device, "link_status"), status)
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
        """A write to `command`: sent to the source through the cloud, at most once a second per link."""
        now = self.clock()
        with self._lock:
            if link_id not in self.destinations or not self.dst_enabled.get(link_id, True):
                return
            last = self._command_at.get(link_id)
            if last is not None and now - last < COMMAND_MIN_INTERVAL_S:
                logging.warning("Link %s: commands are too frequent, ignored", link_id)
                return
            self._command_at[link_id] = now
        if len(payload.encode("utf-8")) > MAX_VALUE_BYTES:
            return
        threading.Thread(target=self._post_command, args=(link_id, payload), daemon=True).start()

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
