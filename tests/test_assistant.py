# pylint: disable=redefined-outer-name
import json
import subprocess
from http import HTTPStatus as status
from unittest.mock import MagicMock, patch

import pytest

from wb.cloud_agent.handlers.events import make_event_request
from wb.cloud_agent.handlers.provider import unbind_provider
from wb.cloud_agent.services import assistant
from wb.cloud_agent.settings import AppSettings

CA_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl cloud-ca"
NEXT_CA_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBn5Bq1Wm5XJ2yUU0cE8aaa9ZQK7yq8PFDZfyyNjv3qX"


@pytest.fixture
def paths(tmp_path, monkeypatch):
    providers_dir = tmp_path / "providers"
    sshd_dir = tmp_path / "sshd_config.d"
    sshd_dir.mkdir()
    result = {
        "providers": providers_dir,
        "ca_keys": tmp_path / "assistant" / "trusted_user_ca_keys",
        "principals": tmp_path / "assistant" / "authorized_principals",
        "sshd_config": sshd_dir / "wb-cloud-agent-assistant.conf",
    }
    monkeypatch.setattr(assistant, "APP_DATA_PROVIDERS_DIR", str(providers_dir))
    monkeypatch.setattr(assistant, "ASSISTANT_TRUSTED_CA_KEYS", str(result["ca_keys"]))
    monkeypatch.setattr(assistant, "ASSISTANT_AUTHORIZED_PRINCIPALS", str(result["principals"]))
    monkeypatch.setattr(assistant, "ASSISTANT_SSHD_CONFIG", str(result["sshd_config"]))
    return result


@pytest.fixture
def run():
    with patch("wb.cloud_agent.services.assistant._run") as mock_run:
        yield mock_run


@pytest.fixture
def ensure_user():
    with patch("wb.cloud_agent.services.assistant.ensure_assistant_user") as mock_ensure:
        yield mock_ensure


def provider(paths, name):
    settings = AppSettings(provider_name=name, skip_conf_file=True)
    settings.assistant_ssh_config = paths["providers"] / name / "assistant_ssh.json"
    return settings


def commands(run):
    return [call.args[0] for call in run.call_args_list]


@pytest.mark.usefixtures("ensure_user")
def test_keys_enable_access_for_assistant_only(paths, run):
    settings = provider(paths, "wirenboard.cloud")

    assistant.update_assistant_ssh_ca(
        settings, {"caPublicKeys": [CA_KEY], "principals": ["AKIBNL5X"]}, MagicMock()
    )

    assert paths["ca_keys"].read_text() == f"{CA_KEY}\n"
    assert paths["principals"].read_text() == "AKIBNL5X\n"
    config = paths["sshd_config"].read_text()
    assert config.splitlines()[1] == "Match User wb-cloud-assistant"
    assert "PasswordAuthentication no" in config
    assert "DisableForwarding yes" in config
    assert commands(run) == [["sshd", "-t"], ["systemctl", "try-reload-or-restart", "ssh.service"]]
    assert json.loads(settings.assistant_ssh_config.read_text(encoding="utf-8")) == {
        "ca_public_keys": [CA_KEY],
        "principals": ["AKIBNL5X"],
    }


@pytest.mark.usefixtures("ensure_user")
def test_same_keys_again_do_not_reload_sshd(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    payload = {"caPublicKeys": [CA_KEY], "principals": ["AKIBNL5X"]}
    assistant.update_assistant_ssh_ca(settings, payload, MagicMock())
    run.reset_mock()

    assistant.update_assistant_ssh_ca(settings, payload, MagicMock())

    assert not run.called


@pytest.mark.usefixtures("ensure_user", "run")
def test_keys_of_all_providers_are_trusted(paths):
    assistant.update_assistant_ssh_ca(
        provider(paths, "wirenboard.cloud"),
        {"caPublicKeys": [CA_KEY], "principals": ["AKIBNL5X"]},
        MagicMock(),
    )
    assistant.update_assistant_ssh_ca(
        provider(paths, "on-premise.example"),
        {"caPublicKeys": [NEXT_CA_KEY], "principals": ["AKIBNL5X"]},
        MagicMock(),
    )

    assert sorted(paths["ca_keys"].read_text().splitlines()) == sorted([CA_KEY, NEXT_CA_KEY])
    assert paths["principals"].read_text() == "AKIBNL5X\n"


@pytest.mark.usefixtures("ensure_user")
def test_empty_keys_disable_access(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    assistant.update_assistant_ssh_ca(
        settings, {"caPublicKeys": [CA_KEY], "principals": ["AKIBNL5X"]}, MagicMock()
    )
    run.reset_mock()

    assistant.update_assistant_ssh_ca(settings, {"caPublicKeys": [], "principals": ["AKIBNL5X"]}, MagicMock())

    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()
    assert not paths["principals"].exists()
    assert not settings.assistant_ssh_config.exists()
    assert commands(run) == [["sshd", "-t"], ["systemctl", "try-reload-or-restart", "ssh.service"]]


@pytest.mark.usefixtures("ensure_user", "run")
def test_one_provider_left_keeps_access(paths):
    cloud = provider(paths, "wirenboard.cloud")
    on_premise = provider(paths, "on-premise.example")
    assistant.update_assistant_ssh_ca(cloud, {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock())
    assistant.update_assistant_ssh_ca(
        on_premise, {"caPublicKeys": [NEXT_CA_KEY], "principals": ["A1"]}, MagicMock()
    )

    assistant.update_assistant_ssh_ca(cloud, {"caPublicKeys": []}, MagicMock())

    assert paths["ca_keys"].read_text() == f"{NEXT_CA_KEY}\n"
    assert paths["sshd_config"].exists()


def test_no_keys_change_nothing(paths, run, ensure_user):
    assistant.update_assistant_ssh_ca(provider(paths, "wirenboard.cloud"), {"caPublicKeys": []}, MagicMock())

    assert not paths["sshd_config"].exists()
    assert not run.called
    assert not ensure_user.called


@pytest.mark.usefixtures("ensure_user")
def test_rejected_config_is_rolled_back(paths, run):
    run.side_effect = subprocess.CalledProcessError(255, ["sshd", "-t"])

    with pytest.raises(assistant.AssistantSshError):
        assistant.update_assistant_ssh_ca(
            provider(paths, "wirenboard.cloud"), {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock()
        )

    assert not paths["sshd_config"].exists()
    assert commands(run) == [["sshd", "-t"]]


@pytest.mark.usefixtures("ensure_user")
def test_rejected_config_restores_previous_one(paths, run):
    paths["sshd_config"].write_text("# previous\n")
    run.side_effect = subprocess.CalledProcessError(255, ["sshd", "-t"])

    with pytest.raises(assistant.AssistantSshError):
        assistant.update_assistant_ssh_ca(
            provider(paths, "wirenboard.cloud"), {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock()
        )

    assert paths["sshd_config"].read_text() == "# previous\n"


@pytest.mark.usefixtures("ensure_user")
def test_missing_drop_in_dir_is_an_error(paths, run, monkeypatch, tmp_path):
    monkeypatch.setattr(assistant, "ASSISTANT_SSHD_CONFIG", str(tmp_path / "absent" / "assistant.conf"))

    with pytest.raises(assistant.AssistantSshError):
        assistant.update_assistant_ssh_ca(
            provider(paths, "wirenboard.cloud"), {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock()
        )

    assert not run.called


@pytest.mark.parametrize(
    "payload",
    [
        {"caPublicKeys": "ssh-ed25519 AAAA", "principals": ["A1"]},
        {"caPublicKeys": [f"{CA_KEY}\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL"], "principals": ["A1"]},
        {"caPublicKeys": ['cert-authority,principals="root" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI']},
        {"caPublicKeys": [CA_KEY], "principals": ["root,admin"]},
        {"caPublicKeys": [CA_KEY], "principals": ["A1\nroot"]},
        {"caPublicKeys": [CA_KEY], "principals": []},
        {"caPublicKeys": [CA_KEY]},
        {"caPublicKeys": [CA_KEY] * 17, "principals": ["A1"]},
    ],
)
@pytest.mark.usefixtures("ensure_user")
def test_invalid_payload_changes_nothing(paths, run, payload):
    settings = provider(paths, "wirenboard.cloud")

    with pytest.raises(assistant.AssistantSshError):
        assistant.update_assistant_ssh_ca(settings, payload, MagicMock())

    assert not settings.assistant_ssh_config.exists()
    assert not paths["sshd_config"].exists()
    assert not run.called


@pytest.mark.usefixtures("ensure_user", "run")
def test_broken_state_of_another_provider_is_ignored(paths):
    broken = paths["providers"] / "broken" / "assistant_ssh.json"
    broken.parent.mkdir(parents=True)
    broken.write_text('{"ca_public_keys": ["ssh-ed25519 AAAA\\nevil"], "principals": ["A1"]}')

    assistant.update_assistant_ssh_ca(
        provider(paths, "wirenboard.cloud"), {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock()
    )

    assert paths["ca_keys"].read_text() == f"{CA_KEY}\n"


def test_user_is_created_when_missing(run):
    with (
        patch("wb.cloud_agent.services.assistant.pwd.getpwnam", side_effect=KeyError),
        patch("wb.cloud_agent.services.assistant.grp.getgrnam") as getgrnam,
    ):
        getgrnam.return_value.gr_mem = []
        assistant.ensure_assistant_user()

    assert commands(run)[0][:2] == ["adduser", "--system"]
    assert commands(run)[0][-1] == "wb-cloud-assistant"
    assert commands(run)[1] == ["adduser", "wb-cloud-assistant", "systemd-journal"]


def test_existing_user_is_left_alone(run):
    with (
        patch("wb.cloud_agent.services.assistant.pwd.getpwnam"),
        patch("wb.cloud_agent.services.assistant.grp.getgrnam") as getgrnam,
    ):
        getgrnam.return_value.gr_mem = ["wb-cloud-assistant"]
        assistant.ensure_assistant_user()

    assert not run.called


def test_missing_group_is_skipped(run):
    with (
        patch("wb.cloud_agent.services.assistant.pwd.getpwnam"),
        patch("wb.cloud_agent.services.assistant.grp.getgrnam", side_effect=KeyError),
    ):
        assistant.ensure_assistant_user()

    assert not run.called


@pytest.mark.usefixtures("ensure_user", "run")
def test_unbind_drops_provider_keys(paths):
    settings = provider(paths, "wirenboard.cloud")
    assistant.update_assistant_ssh_ca(settings, {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock())
    settings.frp_config = paths["providers"] / "frpc.conf"
    settings.metrics_script = paths["providers"] / "metrics_collector.py"
    settings.metrics_vars_config = paths["providers"] / "metrics_collector.conf"
    settings.metrics_last_uid = paths["providers"] / "metrics_last_uid"

    with (
        patch("wb.cloud_agent.handlers.provider.stop_metrics_health_monitor"),
        patch("wb.cloud_agent.handlers.provider.try_stop_and_disable_service"),
        patch("wb.cloud_agent.handlers.provider.write_activation_link"),
    ):
        unbind_provider(settings, {}, MagicMock())

    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()


@pytest.mark.usefixtures("ensure_user")
def test_unbind_survives_sshd_failure(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    assistant.update_assistant_ssh_ca(settings, {"caPublicKeys": [CA_KEY], "principals": ["A1"]}, MagicMock())
    run.side_effect = subprocess.CalledProcessError(255, ["sshd", "-t"])
    settings.frp_config = paths["providers"] / "frpc.conf"
    settings.metrics_script = paths["providers"] / "metrics_collector.py"
    settings.metrics_vars_config = paths["providers"] / "metrics_collector.conf"
    settings.metrics_last_uid = paths["providers"] / "metrics_last_uid"

    with (
        patch("wb.cloud_agent.handlers.provider.stop_metrics_health_monitor"),
        patch("wb.cloud_agent.handlers.provider.try_stop_and_disable_service"),
        patch("wb.cloud_agent.handlers.provider.write_activation_link") as write_link,
    ):
        unbind_provider(settings, {}, MagicMock())

    write_link.assert_called_once()
    assert not paths["ca_keys"].exists()


def test_failed_event_is_confirmed_as_not_applied(settings):
    event_data = {"id": "event-ca", "code": "update_assistant_ssh_ca", "payload": {"caPublicKeys": "bad"}}

    with (
        patch("wb.cloud_agent.handlers.events.do_curl", return_value=(event_data, status.OK)),
        patch("wb.cloud_agent.handlers.events.event_confirm") as confirm,
    ):
        make_event_request(settings, MagicMock())

    confirm.assert_called_once_with(settings, "event-ca", applied=False)
