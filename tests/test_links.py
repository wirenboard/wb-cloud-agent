# pylint: disable=redefined-outer-name, protected-access
import json
from unittest.mock import MagicMock, patch

import pytest

from wb.cloud_agent.handlers.events import make_event_request
from wb.cloud_agent.services.links import LINK_HEARTBEAT_S, LinkManager, update_link_sources

LINK = "11111111-1111-1111-1111-111111111111"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def mqtt():
    m = MagicMock()
    m.link_manager = None
    return m


@pytest.fixture
def manager(settings, mqtt, clock):
    return LinkManager(settings, mqtt, clock=clock)


@pytest.fixture
def curl():
    with patch("wb.cloud_agent.services.links.do_curl", return_value=({}, 200)) as mock:
        yield mock


def published(mqtt):
    return {c.args[0]: c.args[1] for c in mqtt.publish_raw.call_args_list}


def sent_values(curl):
    return [[v["value"] for v in c.kwargs["params"]["values"]] for c in curl.call_args_list]


def test_source_publishes_first_value_then_only_changes(manager, curl, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    assert manager.flush() == 1
    assert sent_values(curl) == [["1"]]
    clock.now += 2
    assert manager.flush() == 0  # nothing changed, heartbeat is not due
    manager._on_source(LINK, "0")
    assert manager.flush() == 1
    assert sent_values(curl)[-1] == ["0"]


def test_burst_is_limited_per_link_and_last_value_wins(manager, curl, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    manager.flush()
    for value in ("0", "1", "0"):
        clock.now += 0.1
        manager._on_source(LINK, value)
        assert manager.flush() == 0  # under the minimal interval: held back
    clock.now += 1
    assert manager.flush() == 1
    assert sent_values(curl)[-1] == ["0"]  # the newest value, not the first held one
    assert curl.call_count == 2


def test_heartbeat_repeats_the_value(manager, curl, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    manager.flush()
    clock.now += LINK_HEARTBEAT_S + 1
    assert manager.flush() == 1
    assert sent_values(curl)[-1] == ["1"]


def test_failed_put_keeps_value_for_retry_and_shows_error(manager, mqtt, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    with patch("wb.cloud_agent.services.links.do_curl", side_effect=OSError("down")):
        assert manager.flush() == 0
    assert published(mqtt)[f"/devices/cloud-link-out/controls/{LINK}"] == "error"
    clock.now += 2
    with patch("wb.cloud_agent.services.links.do_curl", return_value=({}, 200)) as ok:
        assert manager.flush() == 1
    assert sent_values(ok) == [["1"]]
    assert published(mqtt)[f"/devices/cloud-link-out/controls/{LINK}"] == "publishing"


def test_value_changed_during_request_stays_dirty(manager, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")

    def put(*_a, **_k):
        manager._on_source(LINK, "0")  # the control changed while curl runs
        return {}, 200

    with patch("wb.cloud_agent.services.links.do_curl", side_effect=put):
        manager.flush()
    assert manager.sources[LINK]["dirty"] is True


def test_cloud_link_device_is_never_published(manager, mqtt, curl):
    manager.set_sources([{"id": LINK, "device": f"cloud-link-{LINK}", "control": "value"}])
    assert not manager.sources
    mqtt.subscribe_topic.assert_not_called()
    manager.set_sources([{"id": LINK, "device": "cloud-link-out", "control": LINK}])
    assert not manager.sources


@pytest.mark.parametrize("device,control", [("a/b", "c"), ("a", "b/c"), ("a#", "c"), ("", "c"), ("a", "")])
def test_bad_names_are_rejected(manager, device, control):
    manager.set_sources([{"id": LINK, "device": device, "control": control}])
    assert not manager.sources


def test_at_most_ten_outgoing_links(manager):
    manager.set_sources([{"id": f"id{i}", "device": "d", "control": f"c{i}"} for i in range(15)])
    assert len(manager.sources) == 10


def test_removed_source_is_unsubscribed_and_its_controls_cleared(manager, mqtt):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager.set_sources([])
    mqtt.unsubscribe_topic.assert_any_call("/devices/relay/controls/K1")
    assert published(mqtt)[f"/devices/cloud-link-out/controls/{LINK}"] == ""


def test_source_disabled_locally_publishes_nothing(manager, curl):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    manager._on_src_enabled(LINK, "0")
    assert manager.flush() == 0
    assert curl.call_args_list[-1].kwargs["endpoint"] == "link-state/"
    assert curl.call_args_list[-1].kwargs["params"] == {"links": [{"link": LINK, "enabled": False}]}


def item(status="ok", value="1"):
    return {
        "id": LINK,
        "device": "relay",
        "control": "K1",
        "value": value,
        "sourceTs": "2026-12-05T10:00:00+00:00",
        "status": status,
    }


def test_destination_device_is_created_with_value_and_status(manager, mqtt):
    manager.set_destinations([item()])
    topics = published(mqtt)
    dev = f"/devices/cloud-link-{LINK}"
    assert topics[f"{dev}/controls/value"] == "1"
    assert topics[f"{dev}/controls/link_status"] == "ok"
    assert json.loads(topics[f"{dev}/meta/name"])["en"] == "Link relay/K1"
    assert json.loads(topics[f"{dev}/controls/value/meta"])["readonly"] is True


def test_destination_without_value_shows_status_only(manager, mqtt):
    manager.set_destinations([{**item("stale"), "value": None}])
    topics = published(mqtt)
    assert topics[f"/devices/cloud-link-{LINK}/controls/link_status"] == "stale"
    assert f"/devices/cloud-link-{LINK}/controls/value" not in topics


def test_destination_removed_when_link_is_gone(manager, mqtt):
    manager.set_destinations([item()])
    mqtt.publish_raw.reset_mock()
    manager.set_destinations([])
    topics = published(mqtt)
    assert topics[f"/devices/cloud-link-{LINK}/controls/value"] == ""
    assert topics[f"/devices/cloud-link-{LINK}/meta/name"] == ""
    mqtt.unsubscribe_topic.assert_any_call(f"/devices/cloud-link-{LINK}/controls/command/on")


def test_destination_disabled_locally_keeps_old_value_and_tells_the_cloud(manager, mqtt, curl):
    manager.set_destinations([item()])
    manager._on_dst_enabled(LINK, "0")
    assert published(mqtt)[f"/devices/cloud-link-{LINK}/controls/link_status"] == "disabled"
    assert curl.call_args.kwargs["params"] == {"links": [{"link": LINK, "enabled": False}]}
    mqtt.publish_raw.reset_mock()
    manager.set_destinations([item(value="0")])
    assert f"/devices/cloud-link-{LINK}/controls/value" not in published(mqtt)  # no new value while disabled


def test_command_goes_to_cloud_and_is_rate_limited(manager, curl, clock):
    manager.set_destinations([item()])
    with patch("wb.cloud_agent.services.links.threading.Thread") as thread:
        manager._on_command(LINK, "1")
        manager._on_command(LINK, "0")  # same second: dropped
        assert thread.call_count == 1
        clock.now += 1.5
        manager._on_command(LINK, "0")
        assert thread.call_count == 2


def test_command_post_body(manager, curl):
    manager._post_command(LINK, "1")
    assert curl.call_args.kwargs["endpoint"] == "link-command/"
    assert curl.call_args.kwargs["params"] == {"link": LINK, "value": "1"}


def test_command_for_unknown_link_or_oversize_is_ignored(manager):
    with patch("wb.cloud_agent.services.links.threading.Thread") as thread:
        manager._on_command("nope", "1")
        manager.set_destinations([item()])
        manager._on_command(LINK, "x" * 9000)
        thread.assert_not_called()


def test_cloud_command_is_written_to_the_source_control(manager, mqtt):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    ok = manager.apply_command({"link": LINK, "device": "relay", "control": "K1", "value": "1"})
    assert ok
    mqtt.publish_raw.assert_called_with("/devices/relay/controls/K1/on", "1", retain=False)


@pytest.mark.parametrize(
    "payload",
    [
        {"link": LINK, "device": "other", "control": "K1", "value": "1"},  # not what the link publishes
        {"link": "unknown", "device": "relay", "control": "K1", "value": "1"},
        {"link": LINK, "device": "relay", "control": "K1", "value": "x" * 9000},
    ],
)
def test_cloud_command_for_other_control_is_refused(manager, mqtt, payload):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    mqtt.publish_raw.reset_mock()
    assert not manager.apply_command(payload)
    assert "/devices/other/controls/K1/on" not in published(mqtt)
    assert not any(t.endswith("/on") for t in published(mqtt))


def test_command_refused_when_publishing_is_disabled_locally(manager, mqtt, curl):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_src_enabled(LINK, "0")
    mqtt.publish_raw.reset_mock()
    assert not manager.apply_command({"link": LINK, "device": "relay", "control": "K1", "value": "1"})


def test_republish_after_reconnect(manager, mqtt):
    manager.set_destinations([item()])
    manager.set_sources([{"id": "s1", "device": "relay", "control": "K1"}])
    mqtt.publish_raw.reset_mock()
    manager.republish()
    topics = published(mqtt)
    assert topics[f"/devices/cloud-link-{LINK}/controls/value"] == "1"
    assert topics["/devices/cloud-link-out/controls/s1"] == "publishing"


@pytest.mark.parametrize(
    "code,payload,method",
    [
        ("link_sources", {"links": [{"id": LINK, "device": "relay", "control": "K1"}]}, "set_sources"),
        ("link_values", {"links": [item()]}, "set_destinations"),
        ("link_cmd", {"link": LINK, "device": "relay", "control": "K1", "value": "1"}, "apply_command"),
    ],
)
def test_events_reach_the_manager_and_are_confirmed(settings, code, payload, method):
    mqtt = MagicMock()
    mqtt.link_manager = MagicMock()
    with (
        patch(
            "wb.cloud_agent.handlers.events.do_curl",
            return_value=({"id": "e1", "code": code, "payload": payload}, 200),
        ),
        patch("wb.cloud_agent.handlers.events.event_confirm") as confirm,
    ):
        make_event_request(settings, mqtt)
    getattr(mqtt.link_manager, method).assert_called_once()
    confirm.assert_called_once_with(settings, "e1")


def test_update_link_sources_creates_one_manager(settings):
    mqtt = MagicMock()
    mqtt.link_manager = None
    update_link_sources(settings, {"links": []}, mqtt)
    first = mqtt.link_manager
    update_link_sources(settings, {"links": []}, mqtt)
    assert mqtt.link_manager is first
