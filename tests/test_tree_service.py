# pylint: disable=redefined-outer-name, protected-access
import json
import random
import subprocess
import threading
from unittest.mock import MagicMock

import pytest

from wb.cloud_agent import tree_service as ts
from wb.cloud_agent.handlers.curl import CloudNetworkError

CONFIG = json.dumps(
    {
        "ports": [
            {
                "path": "/dev/ttyRS485-1",
                "enabled": True,
                "devices": [{"slave_id": 21, "device_type": "WB-MR6C", "id": "wb-mr6c_21"}],
            }
        ]
    }
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def collector(tmp_path, clock):
    conf = tmp_path / "wb-mqtt-serial.conf"
    conf.write_text(CONFIG)
    col = ts.TreeCollector(str(conf), clock=clock)
    col.hwconf_path = str(tmp_path / "none-hw")
    col.boards_dir = str(tmp_path / "none-boards")
    col.model_path = str(tmp_path / "none-model")
    col.fw_version_path = str(tmp_path / "none-fw")
    col.template_dirs = (str(tmp_path / "none-tpl"),)
    return col


def feed(col, clock, *items):
    for topic, payload in items:
        col.note(topic, payload)
    clock.now += ts.QUIET_S + 0.1  # the retained dump is over


def ready(col, clock):
    feed(col, clock, ("/devices/wb-mr6c_21/meta", "{}"), ("/devices/wb-mr6c_21/controls/Serial", "123"))


def make_sender(collector, clock, replies):
    send = MagicMock(side_effect=replies)
    return ts.TreeSender(MagicMock(), collector, send=send, clock=clock), send


def test_nothing_is_sent_before_the_retained_dump_is_over(collector, clock):
    sender, send = make_sender(collector, clock, [])
    sender.step()
    collector.note("/devices/wb-mr6c_21/meta", "{}")
    sender.step()
    send.assert_not_called()


def test_full_snapshot_is_sent_gzipped_and_a_quiet_tree_is_not_repeated(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200), ({}, 200)])
    sender.step()
    _, kw = send.call_args
    assert kw["method"] == "put" and kw["endpoint"] == "device-tree/" and kw["compress_request_body"] is True
    body = kw["params"]
    assert set(body) == {"h", "v", "nodes"} and any(n["id"] == "dev:wb-mr6c_21" for n in body["nodes"])
    for _ in range(100):  # an hour of silence
        clock.now += ts.TICK_S * 9
        sender.step()
        if clock.now > 1000 + 3600:
            break
    assert send.call_count == 1
    clock.now += ts.RESEND_S
    sender.step()
    assert send.call_count == 2 and "nodes" in send.call_args.kwargs["params"]


def run_until_sent(sender, send, clock, before, limit=60.0):
    """Steps with the real tick; returns seconds until the next PUT (``None`` when none within the limit)."""
    start = clock.now
    while clock.now - start <= limit:
        sender.step()
        if send.call_count > before:
            return clock.now - start
        clock.now += ts.TICK_S
    return None


def test_change_right_after_a_put_goes_out_within_fifteen_seconds(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 5)
    sender.step()
    clock.now += 0.5
    collector.note("/devices/wb-mr6c_21/meta/error", "r")
    delay = run_until_sent(sender, send, clock, 1)
    assert delay is not None and delay <= 15
    assert delay >= ts.MIN_SEND_INTERVAL_S - 0.5 - ts.TICK_S  # the interval is respected
    dev = [n for n in send.call_args.kwargs["params"]["nodes"] if n["id"] == "dev:wb-mr6c_21"][0]
    assert dev["status"] in ("error", "partial")


def test_change_after_a_quiet_time_goes_out_after_the_debounce_only(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 5)
    sender.step()
    clock.now += 600
    collector.note("/devices/wb-mr6c_21/meta/error", "r")
    delay = run_until_sent(sender, send, clock, 1)
    assert delay is not None and ts.DEBOUNCE_S <= delay <= ts.DEBOUNCE_S + ts.TICK_S


def test_flapping_device_gives_at_most_one_put_per_interval(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 1000)
    sender.step()
    start = clock.now
    rnd = random.Random(3)
    for i in range(300):  # every second for five minutes the device flips
        collector.note("/devices/wb-mr6c_21/meta/error", "r" if i % 2 else "")
        clock.now += 1
        if rnd.random() < 0.4:  # the tick is not in step with the flapping
            sender.step()
    assert send.call_count - 1 <= (clock.now - start) / ts.MIN_SEND_INTERVAL_S + 1
    assert send.call_count > 5  # and it is still reported


def test_a_burst_of_changes_is_sent_once_and_not_later_than_the_limit(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 5)
    sender.step()
    clock.now += 600
    for i in range(10):  # a change every second: the debounce never sees silence
        collector.note("/devices/wb-mr6c_21/meta/error", "r%d" % i)
        clock.now += 1
        sender.step()
    assert send.call_count == 2  # sent at the limit, not after the burst


def test_new_broker_session_sends_the_fresh_tree_again(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 3)
    sender.step()
    clock.now += 60
    collector.reset()
    feed(collector, clock, ("/devices/wb-mr6c_21/meta", "{}"), ("/devices/wb-mr6c_21/controls/Serial", "999"))
    sender.step()
    assert send.call_count == 2
    sent = send.call_args.kwargs["params"]["nodes"]
    assert [n for n in sent if n["id"] == "dev:wb-mr6c_21"][0]["props"]["serial"] == "999"


def test_old_cloud_404_is_not_an_error_and_is_retried_rarely(collector, clock, caplog):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 404), ({}, 200)])
    sender.step()
    clock.now += 3600
    sender.step()
    assert send.call_count == 1
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    clock.now += ts.NOT_SUPPORTED_RETRY_S + 1
    sender.step()
    assert send.call_count == 2 and sender.sent_full == 1


@pytest.mark.parametrize(
    "failure",
    [CloudNetworkError("down"), subprocess.TimeoutExpired("curl", 1), RuntimeError("boom"), ({}, 500)],
    ids=["network", "timeout", "exception", "http-500"],
)
def test_failures_back_off_and_never_raise(collector, clock, failure):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [failure, ({}, 200)])
    sender.step()
    assert send.call_count == 1
    clock.now += ts.BACKOFF_START_S - 1
    sender.step()
    assert send.call_count == 1
    clock.now += 2
    sender.step()
    assert send.call_count == 2 and sender.sent_full == 1


def test_backoff_grows_up_to_the_limit(collector, clock):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 500)] * 10)
    for _ in range(8):
        sender.step()
        clock.now += ts.BACKOFF_MAX_S + 1
    assert sender._backoff == ts.BACKOFF_MAX_S


def test_broken_tree_does_not_kill_the_sender(collector, clock, monkeypatch):
    ready(collector, clock)
    monkeypatch.setattr(ts.tree_mod, "validate", MagicMock(side_effect=ValueError("bad")))
    sender, send = make_sender(collector, clock, [])
    sender.step()
    send.assert_not_called()


def test_failed_build_is_not_a_network_failure_and_keeps_the_change(collector, clock, monkeypatch):
    ready(collector, clock)
    sender, send = make_sender(collector, clock, [({}, 200)] * 3)
    boom = MagicMock(side_effect=ValueError("bad"))
    monkeypatch.setattr(ts.tree_mod, "validate", boom)
    sender.step()
    send.assert_not_called()
    assert sender._backoff == ts.BACKOFF_START_S  # no backoff of the cloud
    monkeypatch.setattr(ts.tree_mod, "validate", lambda _nodes: None)
    clock.now += ts.MIN_SEND_INTERVAL_S + ts.DEBOUNCE_S
    sender.step()
    assert send.call_count == 1  # the change was not lost


def test_errors_flapping_all_the_time_do_not_hold_the_tree_back(collector, clock):
    collector.note("/devices/wb-mr6c_21/meta", "{}")
    sender, send = make_sender(collector, clock, [({}, 200)])
    for _ in range(int(ts.SETTLE_MAX_S / 1.0) + 2):  # a message every second: never quiet for QUIET_S
        clock.now += 1.0
        collector.note("/devices/wb-mr6c_21/meta/error", "r" if clock.now % 2 else "")
        sender.step()
    assert send.call_count == 1


def test_new_broker_session_forgets_what_was_removed(collector, clock):
    ready(collector, clock)
    assert collector.settled()
    collector.note("/devices/metrics/controls/ram_used", "100")
    assert collector.settled()  # live values do not count as changes
    collector.reset()
    assert not collector.settled()
    collector.note("/devices/other/meta", "{}")
    clock.now += ts.QUIET_S + 0.1
    ids = {n["id"] for n in collector.build()["nodes"]}
    assert "dev:wb-mr6c_21" in ids  # still from the config, but seen only through MQTT
    assert collector._seen == {"other"}


def test_collector_notes_the_topics_of_the_tree(collector):
    n = collector.note
    n("/devices/d1/meta", "{}")
    n("/devices/d1/controls/serial", "5")
    n("/devices/d1/controls/Other", "x")  # not needed
    n("/devices/d1/controls/x/meta/error", "r")
    n("/wb-device-manager/state", "not json")
    n("zigbee2mqtt/bridge/state", json.dumps({"state": "online"}))
    n("zigbee2mqtt/lamp/availability", "offline")
    n("zigbee2mqtt/bridge/devices", "[1, 2]")
    assert collector._seen == {"d1"} and collector._cache == {"/devices/d1/controls/serial": "5"}
    assert collector._errors == {"d1": {"/devices/d1/controls/x/meta/error": "r"}}
    assert collector._zb_online is True and collector._zb_avail == {"lamp": False}
    assert collector._zb_devices == [1, 2]
    n("/devices/d1/meta", "")
    n("/devices/d1/meta/error", "")
    n("/devices/d1/controls/x/meta/error", "")
    assert collector._seen == set() and collector._errors == {}


def test_hostile_payloads_do_not_raise(collector):
    for topic in (
        "/devices/d1/meta",
        "zigbee2mqtt/bridge/devices",
        "/wb-device-manager/state",
        "zigbee2mqtt/bridge/state",
    ):
        for payload in ("\x00\xff", "{" * 10000, "null", "[[[]]]", "9" * 5000):
            collector.note(topic, payload)
    collector.build()


def test_subscriptions_cover_the_collected_topics():
    wanted = {"/devices/+/meta", "/wb-device-manager/state", "/devices/+/controls/serial"}
    assert wanted | {"/devices/+/controls/FW Version"} <= set(ts.SUBSCRIPTIONS)


def test_on_connect_resets_and_subscribes(collector):
    client = MagicMock()
    collector.note("/devices/d1/meta", "{}")
    ts._make_on_connect(collector)(client, None, None, 0)
    assert collector._seen == set()
    assert {c.args[0] for c in client.subscribe.call_args_list} == set(ts.SUBSCRIPTIONS)
    client.reset_mock()
    ts._make_on_connect(collector)(client, None, None, 5)
    client.subscribe.assert_not_called()


@pytest.mark.parametrize("broker_up", [False, True])
def test_start_never_raises_or_blocks_and_stops_with_event(monkeypatch, tmp_path, broker_up):
    import wb_common.mqtt_client as mc  # pylint:disable=import-outside-toplevel

    client = MagicMock()

    def connect(*_a, **_k):
        if not broker_up:
            raise OSError("no broker")
        return client

    monkeypatch.setattr(mc, "MQTTClient", connect)
    stop = threading.Event()
    settings = MagicMock(provider_name="test", broker_url="unix:///nonexistent.sock")
    threads = ts.start_tree_service(settings, stop, str(tmp_path / "none.conf"))
    if not broker_up:
        assert not threads
        return
    assert len(threads) == 1 and threads[0].daemon
    stop.set()
    threads[0].join(timeout=5)
    assert not threads[0].is_alive()
    client.stop.assert_called_once()


def test_collector_keeps_readable_channels_only(collector):
    n = collector.note
    n("/devices/d1/controls/K1/meta", json.dumps({"type": "switch"}))
    n("/devices/d1/controls/Btn/meta", json.dumps({"type": "pushbutton"}))
    n("/devices/d1/controls/Bad/meta", "not json")
    assert collector._controls == {"d1": {"K1"}}
    n("/devices/d1/controls/K1/meta", "")
    assert collector._controls == {}
