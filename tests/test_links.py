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


def test_restarted_agent_takes_switches_from_the_cloud(manager, mqtt, curl):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1", "enabled": False}])
    assert manager.src_enabled[LINK] is False
    assert published(mqtt)["/devices/cloud-link-out/controls/" + LINK + "-enabled"] == "0"
    manager._on_source(LINK, "1")
    assert manager.flush() == 0  # paused stays paused after the restart
    manager.set_destinations([{"id": "d1", "device": "cloud-link-t", "control": "x", "enabled": False}])
    assert manager.dst_enabled["d1"] is False


def test_source_switched_on_again_sends_current_value_at_once(manager, curl):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    assert manager.flush() == 1
    manager._on_src_enabled(LINK, "0")
    manager._on_source(LINK, "2")
    assert manager.flush() == 0
    manager._on_src_enabled(LINK, "1")
    manager.clock = (
        lambda: 1e9
    )  # past the minimum interval, far before the heartbeat is irrelevant: dirty decides
    assert manager.flush() == 1


DST = "cloud-link-relay-k1"
DEV = f"/devices/{DST}"


def item(status="ok", value="1", **extra):
    return {
        "id": LINK,
        "device": DST,
        "control": "K1",
        "value": value,
        "sourceTs": "2026-12-05T10:00:00+00:00",
        "status": status,
        **extra,
    }


def test_destination_device_is_created_with_value_and_status(manager, mqtt):
    manager.set_destinations([item()])
    topics = published(mqtt)
    dev = DEV
    assert topics[f"{dev}/controls/value"] == "1"
    assert topics[f"{dev}/controls/link_status"] == "ok"
    assert json.loads(topics[f"{dev}/meta/name"])["en"] == f"Link {DST}/K1"
    assert json.loads(topics[f"{dev}/controls/value/meta"])["readonly"] is True


def test_destination_without_value_shows_status_only(manager, mqtt):
    manager.set_destinations([{**item("stale"), "value": None}])
    topics = published(mqtt)
    assert topics[f"{DEV}/controls/link_status"] == "stale"
    assert f"{DEV}/controls/value" not in topics


def test_destination_removed_when_link_is_gone(manager, mqtt):
    manager.set_destinations([item()])
    mqtt.publish_raw.reset_mock()
    manager.set_destinations([])
    topics = published(mqtt)
    assert topics[f"{DEV}/controls/value"] == ""
    assert topics[f"{DEV}/meta/name"] == ""
    mqtt.unsubscribe_topic.assert_any_call(f"{DEV}/controls/enabled/on")
    assert topics[f"{DEV}/controls/value/meta/error"] == ""


def test_destination_disabled_locally_keeps_old_value_and_tells_the_cloud(manager, mqtt, curl):
    manager.set_destinations([item()])
    manager._on_dst_enabled(LINK, "0")
    assert published(mqtt)[f"{DEV}/controls/link_status"] == "disabled"
    assert curl.call_args.kwargs["params"] == {"links": [{"link": LINK, "enabled": False}]}
    mqtt.publish_raw.reset_mock()
    manager.set_destinations([item(value="0")])
    assert f"{DEV}/controls/value" not in published(mqtt)  # no new value while disabled


def test_command_goes_to_cloud_and_is_rate_limited(manager, curl, clock):
    manager.set_destinations([item(allowCommand=True)])
    with (
        patch("wb.cloud_agent.services.links.threading.Thread") as thread,
        patch("wb.cloud_agent.services.links.threading.Timer"),
    ):
        manager._on_command(LINK, "1")
        manager._on_command(LINK, "0")  # same second: waits for the interval
        assert thread.call_count == 1
        clock.now += 1.5
        manager._on_command(LINK, "0")
        assert thread.call_count == 2


def test_slider_commands_over_the_limit_last_one_wins(manager, curl, clock):
    manager.set_destinations([item(allowCommand=True)])
    with (
        patch("wb.cloud_agent.services.links.threading.Thread"),
        patch("wb.cloud_agent.services.links.threading.Timer") as timer,
    ):
        manager._on_command(LINK, "10")
        clock.now += 0.1
        manager._on_command(LINK, "20")
        manager._on_command(LINK, "30")
        assert timer.call_count == 1  # one timer for the whole burst
        # the cloud lets one command per second in: with the 0.1 s already passed the pending one
        # goes out later than 1 s after the first, with a margin
        assert 0.1 + timer.call_args.args[0] > 1.1
    clock.now += 1.0
    manager._send_pending(LINK)
    assert curl.call_args.kwargs["params"] == {"link": LINK, "value": "30"}
    manager._send_pending(LINK)  # nothing waits any more
    assert curl.call_count == 1


def test_pushbutton_extra_press_is_dropped_not_delayed(manager, clock):
    manager.set_destinations([item(allowCommand=True, meta={"type": "pushbutton"})])
    with (
        patch("wb.cloud_agent.services.links.threading.Thread") as thread,
        patch("wb.cloud_agent.services.links.threading.Timer") as timer,
    ):
        manager._on_command(LINK, "1")
        manager._on_command(LINK, "1")
        assert thread.call_count == 1
        timer.assert_not_called()
    assert LINK not in manager._command_pending


def test_pending_command_is_dropped_when_the_link_is_disabled(manager, curl):
    manager.set_destinations([item(allowCommand=True)])
    with (
        patch("wb.cloud_agent.services.links.threading.Thread"),
        patch("wb.cloud_agent.services.links.threading.Timer"),
    ):
        manager._on_command(LINK, "1")
        manager._on_command(LINK, "2")
    manager._on_dst_enabled(LINK, "0")
    manager._send_pending(LINK)
    curl.assert_called_once()  # only the state report of the switch, not the command
    assert "link-command/" not in str(curl.call_args)


def test_command_post_body(manager, curl):
    manager._post_command(LINK, "1")
    assert curl.call_args.kwargs["endpoint"] == "link-command/"
    assert curl.call_args.kwargs["params"] == {"link": LINK, "value": "1"}


def test_command_for_unknown_link_or_oversize_is_ignored(manager):
    with patch("wb.cloud_agent.services.links.threading.Thread") as thread:
        manager._on_command("nope", "1")
        manager.set_destinations([item(allowCommand=True)])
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
    assert topics[f"{DEV}/controls/value"] == "1"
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


def test_destination_device_is_named_by_the_cloud_slug(manager, mqtt):
    manager.set_destinations([item()])
    assert f"{DEV}/controls/value" in published(mqtt)
    assert not any(LINK in t for t in published(mqtt))


def test_destination_with_a_foreign_name_falls_back_to_the_id(manager, mqtt):
    manager.set_destinations([{**item(), "device": "evil/../x"}])
    assert f"/devices/cloud-link-{LINK}/controls/value" in published(mqtt)


def test_renamed_slug_moves_the_device(manager, mqtt):
    manager.set_destinations([item()])
    mqtt.publish_raw.reset_mock()
    manager.set_destinations([item(device="cloud-link-new")])
    topics = published(mqtt)
    assert topics[f"{DEV}/controls/value"] == ""
    assert topics["/devices/cloud-link-new/controls/value"] == "1"


def test_value_control_copies_the_source_meta(manager, mqtt):
    manager.set_destinations([item(meta={"type": "switch"}, allowCommand=False)])
    meta = json.loads(published(mqtt)[f"{DEV}/controls/value/meta"])
    assert meta["type"] == "switch" and meta["readonly"] is True
    manager.set_destinations(
        [item(meta={"type": "value", "units": "V", "min": 0, "max": 10}, allowCommand=True)]
    )
    meta = json.loads(published(mqtt)[f"{DEV}/controls/value/meta"])
    assert (meta["type"], meta["units"], meta["max"], meta["readonly"]) == ("value", "V", 10, False)
    assert meta["title"]["ru"]


def test_error_flag_follows_the_status(manager, mqtt):
    err = f"{DEV}/controls/value/meta/error"
    manager.set_destinations([item("ok")])
    assert published(mqtt)[err] == ""
    for status in ("stale", "paused", "disabled", "weird"):
        manager.set_destinations([item(status)])
        assert published(mqtt)[err] == "r", status
    manager.set_destinations([item("ok")])
    assert published(mqtt)[err] == ""
    manager._on_dst_enabled(LINK, "0")
    assert published(mqtt)[err] == "r"


def test_value_write_is_a_command_only_when_allowed(manager, mqtt):
    manager.set_destinations([item()])
    subscribed = [c.args[0] for c in mqtt.subscribe_topic.call_args_list]
    assert f"{DEV}/controls/value/on" not in subscribed
    with patch("wb.cloud_agent.services.links.threading.Thread") as thread:
        manager._on_command(LINK, "1")  # even a stray call is refused
        thread.assert_not_called()
    manager.set_destinations([item(allowCommand=True)])
    assert f"{DEV}/controls/value/on" in [c.args[0] for c in mqtt.subscribe_topic.call_args_list]
    manager.set_destinations([item(allowCommand=False)])
    mqtt.unsubscribe_topic.assert_any_call(f"{DEV}/controls/value/on")


def test_no_separate_command_control_any_more(manager, mqtt):
    manager.set_destinations([item(allowCommand=True)])
    assert not any("/controls/command" in t for t in published(mqtt))


def test_source_sends_the_control_meta_and_resends_on_change(manager, curl, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source_meta(
        LINK, json.dumps({"type": "switch", "title": {"en": "x"}, "order": 3, "readonly": False})
    )
    manager._on_source(LINK, "1")
    manager.flush()
    entry = curl.call_args.kwargs["params"]["values"][0]
    assert entry["meta"] == {"type": "switch"}
    clock.now += 2
    assert manager.flush() == 0
    manager._on_source_meta(LINK, json.dumps({"type": "value", "units": "V", "max": 5}))
    assert manager.flush() == 1
    assert curl.call_args.kwargs["params"]["values"][0]["meta"] == {"type": "value", "units": "V", "max": 5}


@pytest.mark.parametrize("payload", ["not json", "[1]", json.dumps({"type": "exploit", "units": {"a": 1}})])
def test_bad_source_meta_is_cleaned(manager, curl, payload):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source_meta(LINK, payload)
    manager._on_source(LINK, "1")
    manager.flush()
    entry = curl.call_args.kwargs["params"]["values"][0]
    assert entry.get("meta", {}) == {}


def test_source_subscribes_to_the_meta_topic(manager, mqtt):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    assert "/devices/relay/controls/K1/meta" in [c.args[0] for c in mqtt.subscribe_topic.call_args_list]


# ---- Q13.8c: backoff, cloud_offline, no pause after a link event -------------------------------


def test_put_errors_back_off_1_2_4_up_to_30_and_reset_on_success(manager, clock):
    manager.set_sources([{"id": LINK, "device": "relay", "control": "K1"}])
    manager._on_source(LINK, "1")
    waits = []
    with patch("wb.cloud_agent.services.links.do_curl", side_effect=OSError("down")) as bad:
        for _ in range(8):
            before = bad.call_count
            manager.flush()
            assert bad.call_count == before + 1
            waits.append(manager._next_put_at - clock.now)
            clock.now += waits[-1] - 0.1
            manager.flush()  # still backing off: no request
            assert bad.call_count == before + 1
            clock.now += 0.1
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]
    with patch("wb.cloud_agent.services.links.do_curl", return_value=({}, 200)) as ok:
        assert manager.flush() == 1
    assert ok.call_count == 1 and manager._backoff == 0
    manager._on_source(LINK, "2")
    clock.now += 1
    with patch("wb.cloud_agent.services.links.do_curl", side_effect=OSError("down")):
        manager.flush()
    assert manager._next_put_at - clock.now == 1  # starts from the beginning again


def test_cloud_offline_after_50s_without_answer_and_back_at_first_answer(manager, mqtt, clock):
    manager.set_destinations([item()])
    manager.note_cloud(False)
    assert published(mqtt)[f"{DEV}/controls/link_status"] == "ok"
    clock.now += 49
    manager.note_cloud(False)
    assert published(mqtt)[f"{DEV}/controls/link_status"] == "ok"
    clock.now += 2
    manager.note_cloud(False)
    topics = published(mqtt)
    assert topics[f"{DEV}/controls/link_status"] == "cloud_offline"
    assert topics[f"{DEV}/controls/value/meta/error"] == "r"
    manager.note_cloud(True)
    topics = published(mqtt)
    assert topics[f"{DEV}/controls/link_status"] == "ok"
    assert topics[f"{DEV}/controls/value/meta/error"] == ""


def test_cloud_offline_is_published_once_and_new_values_keep_it(manager, mqtt, clock):
    manager.set_destinations([item()])
    clock.now += 60
    manager.note_cloud(False)
    mqtt.publish_raw.reset_mock()
    manager.note_cloud(False)
    assert mqtt.publish_raw.call_count == 0
    manager.set_destinations([item(value="5")])  # a late event must not hide the offline state
    assert published(mqtt)[f"{DEV}/controls/link_status"] == "cloud_offline"


def test_disabled_wins_over_cloud_offline(manager, mqtt, clock):
    manager.set_destinations([item()])
    manager._on_dst_enabled(LINK, "0")
    clock.now += 60
    manager.note_cloud(False)
    assert published(mqtt)[f"{DEV}/controls/link_status"] == "disabled"


@pytest.mark.parametrize(
    "code,expected",
    [("link_values", True), ("link_sources", True), ("link_cmd", True), ("update_tunnel_config", False)],
)
def test_make_event_request_says_whether_a_link_event_was_handled(settings, mqtt, code, expected):
    event = {"id": "e1", "code": code, "payload": {}}
    with (
        patch("wb.cloud_agent.handlers.events.do_curl", return_value=(event, 200)),
        patch("wb.cloud_agent.handlers.events.event_confirm"),
        patch.dict("wb.cloud_agent.handlers.events.HANDLERS", {code: MagicMock()}),
    ):
        assert make_event_request(settings, mqtt) is expected


def test_make_event_request_no_content_is_false(settings, mqtt):
    with patch("wb.cloud_agent.handlers.events.do_curl", return_value=(None, 204)):
        assert make_event_request(settings, mqtt) is False


def test_sources_are_resent_when_the_cloud_comes_back(manager):
    manager._add_source(LINK, "d", "c", LINK)
    manager.sources[LINK]["dirty"] = False
    manager.note_cloud(True)
    assert manager.sources[LINK]["dirty"] is False  # an ordinary answer changes nothing
    manager.note_cloud(False)
    manager.note_cloud(True)
    assert manager.sources[LINK]["dirty"] is True


def test_source_controls_are_named_by_the_slug(manager, mqtt):
    manager.set_sources([{"id": LINK, "slug": "temp-hall", "device": "d", "control": "c"}])
    topics = published(mqtt)
    assert topics["/devices/cloud-link-out/controls/temp-hall"] == "publishing"
    assert topics["/devices/cloud-link-out/controls/temp-hall-enabled"] == "1"
    assert not any(LINK in t for t in topics)
    manager._on_src_enabled(LINK, "0")
    assert published(mqtt)["/devices/cloud-link-out/controls/temp-hall"] == "paused"
    mqtt.publish_raw.reset_mock()
    manager.set_sources([])
    assert published(mqtt)["/devices/cloud-link-out/controls/temp-hall"] == ""
    assert published(mqtt)["/devices/cloud-link-out/controls/temp-hall-enabled/meta"] == ""


def test_source_slug_collision_and_bad_slug_fall_back(manager, mqtt):
    other = "2222222222-aaaa"
    manager.set_sources(
        [
            {"id": LINK, "slug": "t", "device": "d", "control": "c"},
            {"id": other, "slug": "t", "device": "d", "control": "e"},
            {"id": "3", "slug": "bad/../x", "device": "d", "control": "f"},
        ]
    )
    assert [s["out"] for s in manager.sources.values()] == ["t", f"t-{other[:8]}", "3"]


def test_destination_device_title_is_the_link_name(manager, mqtt):
    manager.set_destinations([{**item(), "name": "Температура"}])
    assert "Температура" in json.loads(published(mqtt)[f"{DEV}/meta/name"])["ru"]
