# pylint: disable=redefined-outer-name,duplicate-code
import json
import stat
import subprocess
from http import HTTPStatus as status
from unittest.mock import MagicMock, patch

import pytest

from wb.cloud_agent.constants import UNKNOWN_LINK
from wb.cloud_agent.handlers.events import make_event_request
from wb.cloud_agent.handlers.provider import unbind_provider
from wb.cloud_agent.services import assistant
from wb.cloud_agent.services.lifecycle import stop_services_and_del_configs
from wb.cloud_agent.settings import AppSettings

CA_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl cloud-ca"
NEXT_CA_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBn5Bq1Wm5XJ2yUU0cE8aaa9ZQK7yq8PFDZfyyNjv3qX"
SERIAL = "AKIBNL5X"
RELOAD = ["systemctl", "try-reload-or-restart", "ssh.service"]
SSHD_CHECK = ["sshd", "-t"]
BLOCK_NETWORK = ["/usr/lib/wb-cloud-agent/assistant-firewall", "block"]

EXPECTED_SSHD_CONFIG = """# Managed by wb-cloud-agent, do not edit: the file is rewritten by the cloud.
Match User wb-cloud-assistant
    TrustedUserCAKeys {ca_keys}
    AuthorizedPrincipalsFile {principals}
    AuthorizedKeysFile none
    AuthenticationMethods publickey
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    DisableForwarding yes
    PermitTunnel no
    PermitTTY no
    PermitUserRC no
"""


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
    monkeypatch.setattr(assistant, "ASSISTANT_APPLY_LOCK", str(tmp_path / "assistant" / ".apply.lock"))
    return result


@pytest.fixture(autouse=True)
def serial():
    with patch("wb.cloud_agent.services.assistant.get_ctrl_serial_number", return_value=SERIAL):
        yield


@pytest.fixture(autouse=True)
def pkill():
    with patch("wb.cloud_agent.services.assistant.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess([], 0, "", "")
        yield mock_run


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


def enable(settings, keys=(CA_KEY,), principals=(SERIAL,)):
    assistant.update_assistant_ssh_ca(
        settings, {"caPublicKeys": list(keys), "principals": list(principals)}, MagicMock()
    )


def commands(run):
    return [call.args[0] for call in run.call_args_list]


def fail_on(*failing):
    """Break only the named commands, the others pass."""

    def side_effect(command):
        if command in failing:
            raise subprocess.CalledProcessError(1, command)

    return side_effect


def test_keys_enable_access_for_assistant_only(paths, run, ensure_user):
    settings = provider(paths, "wirenboard.cloud")

    enable(settings)

    assert paths["ca_keys"].read_text() == f"{CA_KEY}\n"
    assert paths["principals"].read_text() == f"{SERIAL}\n"
    assert paths["sshd_config"].read_text() == EXPECTED_SSHD_CONFIG.format(
        ca_keys="/var/lib/wb-cloud-agent/assistant/trusted_user_ca_keys",
        principals="/var/lib/wb-cloud-agent/assistant/authorized_principals",
    )
    assert commands(run) == [BLOCK_NETWORK, SSHD_CHECK, RELOAD]
    ensure_user.assert_called_once()
    assert json.loads(settings.assistant_ssh_config.read_text(encoding="utf-8")) == {
        "ca_public_keys": [CA_KEY],
        "principals": [SERIAL],
    }
    assert stat.S_IMODE(settings.assistant_ssh_config.stat().st_mode) == 0o600


@pytest.mark.usefixtures("ensure_user")
def test_same_keys_again_only_recheck_the_network_block(paths, run):
    """The nftables rule may be gone after a reboot or another script: a repeated event adds it again."""
    settings = provider(paths, "wirenboard.cloud")
    enable(settings)
    run.reset_mock()

    enable(settings)

    assert commands(run) == [BLOCK_NETWORK]


@pytest.mark.usefixtures("ensure_user")
def test_access_is_not_enabled_without_the_network_block(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    run.side_effect = fail_on(BLOCK_NETWORK)

    with pytest.raises(assistant.AssistantSshError):
        enable(settings)

    assert commands(run) == [BLOCK_NETWORK]
    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()
    assert not settings.assistant_ssh_config.exists()


@pytest.mark.usefixtures("ensure_user", "run")
def test_keys_of_all_providers_are_trusted(paths):
    enable(provider(paths, "wirenboard.cloud"))
    enable(provider(paths, "on-premise.example"), keys=[NEXT_CA_KEY])

    assert sorted(paths["ca_keys"].read_text().splitlines()) == sorted([CA_KEY, NEXT_CA_KEY])
    assert paths["principals"].read_text() == f"{SERIAL}\n"


@pytest.mark.usefixtures("ensure_user", "run")
def test_only_the_serial_of_this_controller_is_a_principal(paths):
    enable(provider(paths, "wirenboard.cloud"), principals=[SERIAL.lower(), "OTHER123", "root"])

    assert paths["principals"].read_text() == f"{SERIAL.lower()}\n"


@pytest.mark.usefixtures("ensure_user")
def test_principals_of_another_controller_are_rejected(paths, run):
    settings = provider(paths, "wirenboard.cloud")

    with pytest.raises(assistant.AssistantSshError):
        enable(settings, principals=["OTHER123"])

    assert not settings.assistant_ssh_config.exists()
    assert not paths["sshd_config"].exists()
    assert not run.called


@pytest.mark.usefixtures("ensure_user")
def test_empty_keys_disable_access_and_end_sessions(paths, run, pkill):
    settings = provider(paths, "wirenboard.cloud")
    enable(settings)
    run.reset_mock()

    assistant.update_assistant_ssh_ca(settings, {"caPublicKeys": [], "principals": [SERIAL]}, MagicMock())

    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()
    assert not paths["principals"].exists()
    assert not settings.assistant_ssh_config.exists()
    assert commands(run) == [SSHD_CHECK, RELOAD]
    assert pkill.call_args.args[0] == ["pkill", "-KILL", "-u", "wb-cloud-assistant"]


@pytest.mark.usefixtures("ensure_user", "run")
def test_one_provider_left_keeps_access(paths, pkill):
    cloud = provider(paths, "wirenboard.cloud")
    enable(cloud)
    enable(provider(paths, "on-premise.example"), keys=[NEXT_CA_KEY])

    assistant.update_assistant_ssh_ca(cloud, {"caPublicKeys": []}, MagicMock())

    assert paths["ca_keys"].read_text() == f"{NEXT_CA_KEY}\n"
    assert paths["sshd_config"].exists()
    assert not pkill.called


def test_no_keys_change_nothing(paths, run, ensure_user):
    assistant.update_assistant_ssh_ca(provider(paths, "wirenboard.cloud"), {"caPublicKeys": []}, MagicMock())

    assert not paths["sshd_config"].exists()
    assert not run.called
    assert not ensure_user.called


@pytest.mark.usefixtures("ensure_user")
def test_rejected_config_is_rolled_back_with_keys_and_state(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    run.side_effect = fail_on(SSHD_CHECK)

    with pytest.raises(assistant.AssistantSshError):
        enable(settings)

    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()
    assert not paths["principals"].exists()
    assert not settings.assistant_ssh_config.exists()
    assert commands(run) == [BLOCK_NETWORK, SSHD_CHECK]


@pytest.mark.usefixtures("ensure_user")
def test_rejected_keys_of_one_provider_never_reach_sshd_later(paths, run):
    cloud = provider(paths, "wirenboard.cloud")
    run.side_effect = fail_on(SSHD_CHECK)
    with pytest.raises(assistant.AssistantSshError):
        enable(cloud)
    run.side_effect = None

    enable(provider(paths, "on-premise.example"), keys=[NEXT_CA_KEY])

    assert paths["ca_keys"].read_text() == f"{NEXT_CA_KEY}\n"


@pytest.mark.usefixtures("ensure_user")
def test_failed_reload_is_rolled_back_and_retried(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    run.side_effect = fail_on(RELOAD)

    with pytest.raises(assistant.AssistantSshError):
        enable(settings)

    assert not paths["sshd_config"].exists()
    assert not settings.assistant_ssh_config.exists()

    run.side_effect = None
    run.reset_mock()
    enable(settings)

    assert commands(run) == [BLOCK_NETWORK, SSHD_CHECK, RELOAD]


@pytest.mark.usefixtures("ensure_user")
def test_failed_reload_on_disable_keeps_keys_removed(paths, run):
    settings = provider(paths, "wirenboard.cloud")
    enable(settings)
    run.side_effect = fail_on(RELOAD)

    with pytest.raises(assistant.AssistantSshError):
        assistant.update_assistant_ssh_ca(settings, {"caPublicKeys": []}, MagicMock())

    assert not paths["ca_keys"].exists()
    assert paths["sshd_config"].exists()


@pytest.mark.usefixtures("ensure_user")
def test_rejected_config_restores_previous_one(paths, run):
    paths["sshd_config"].write_text("# previous\n")
    run.side_effect = fail_on(SSHD_CHECK)

    with pytest.raises(assistant.AssistantSshError):
        enable(provider(paths, "wirenboard.cloud"))

    assert paths["sshd_config"].read_text() == "# previous\n"


@pytest.mark.usefixtures("ensure_user")
def test_missing_drop_in_dir_is_an_error(paths, run, monkeypatch, tmp_path):
    monkeypatch.setattr(assistant, "ASSISTANT_SSHD_CONFIG", str(tmp_path / "absent" / "assistant.conf"))

    with pytest.raises(assistant.AssistantSshError):
        enable(provider(paths, "wirenboard.cloud"))

    assert not run.called


@pytest.mark.parametrize(
    "payload",
    [
        {"caPublicKeys": "ssh-ed25519 AAAA", "principals": [SERIAL]},
        {"caPublicKeys": [f"{CA_KEY}\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL"], "principals": [SERIAL]},
        {"caPublicKeys": ['cert-authority,principals="root" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI']},
        {"caPublicKeys": [CA_KEY], "principals": ["root,admin"]},
        {"caPublicKeys": [CA_KEY], "principals": [f"{SERIAL}\nroot"]},
        {"caPublicKeys": [CA_KEY], "principals": []},
        {"caPublicKeys": [CA_KEY]},
        {"caPublicKeys": [CA_KEY] * 17, "principals": [SERIAL]},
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
    broken.write_text(f'{{"ca_public_keys": ["ssh-ed25519 AAAA\\nevil"], "principals": ["{SERIAL}"]}}')

    enable(provider(paths, "wirenboard.cloud"))

    assert paths["ca_keys"].read_text() == f"{CA_KEY}\n"


def test_user_is_created_without_home_when_missing(run):
    with (
        patch("wb.cloud_agent.services.assistant.pwd.getpwnam", side_effect=KeyError),
        patch("wb.cloud_agent.services.assistant.grp.getgrnam") as getgrnam,
    ):
        getgrnam.return_value.gr_mem = []
        assistant.ensure_assistant_user()

    adduser = commands(run)[0]
    assert adduser[:2] == ["adduser", "--system"]
    assert "--no-create-home" in adduser
    assert adduser[-1] == "wb-cloud-assistant"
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


def test_failed_command_raises(pkill):
    """Without an exception on a non-zero exit code the sshd -t check would guard nothing."""
    pkill.return_value = subprocess.CompletedProcess(["sshd", "-t"], 255, "", "bad config")

    with pytest.raises(subprocess.CalledProcessError):
        assistant._run(["sshd", "-t"])  # pylint: disable=protected-access


def unbind_settings(paths):
    settings = provider(paths, "wirenboard.cloud")
    settings.frp_config = paths["providers"] / "frpc.conf"
    settings.metrics_script = paths["providers"] / "metrics_collector.py"
    settings.metrics_vars_config = paths["providers"] / "metrics_collector.conf"
    settings.metrics_last_uid = paths["providers"] / "metrics_last_uid"
    return settings


@pytest.mark.usefixtures("ensure_user", "run")
def test_unbind_drops_provider_keys(paths):
    settings = unbind_settings(paths)
    enable(settings)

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
    settings = unbind_settings(paths)
    enable(settings)
    run.side_effect = fail_on(SSHD_CHECK)

    with (
        patch("wb.cloud_agent.handlers.provider.stop_metrics_health_monitor"),
        patch("wb.cloud_agent.handlers.provider.try_stop_and_disable_service"),
        patch("wb.cloud_agent.handlers.provider.write_activation_link") as write_link,
    ):
        unbind_provider(settings, {}, MagicMock())

    write_link.assert_called_once()
    assert not paths["ca_keys"].exists()


@pytest.mark.usefixtures("ensure_user", "run")
def test_deleting_provider_from_cli_drops_its_keys(paths):
    enable(provider(paths, "wirenboard.cloud"))
    provider_dir = paths["providers"] / "wirenboard.cloud"

    with (
        patch("wb.cloud_agent.services.lifecycle.read_activation_link", return_value=UNKNOWN_LINK),
        patch("wb.cloud_agent.services.lifecycle.stop_and_disable_service"),
        patch("wb.cloud_agent.services.lifecycle.event_delete_controller"),
        patch(
            "wb.cloud_agent.services.lifecycle.delete_provider_config",
            side_effect=lambda base, name: (provider_dir / "assistant_ssh.json").unlink(missing_ok=True),
        ),
    ):
        stop_services_and_del_configs(provider(paths, "wirenboard.cloud"), "wirenboard.cloud", unbind=False)

    assert not paths["sshd_config"].exists()
    assert not paths["ca_keys"].exists()


def test_failed_event_is_confirmed_as_not_applied(settings):
    event_data = {"id": "event-ca", "code": "update_assistant_ssh_ca", "payload": {"caPublicKeys": "bad"}}

    with (
        patch("wb.cloud_agent.handlers.events.do_curl", return_value=(event_data, status.OK)),
        patch("wb.cloud_agent.handlers.events.event_confirm") as confirm,
    ):
        make_event_request(settings, MagicMock())

    confirm.assert_called_once_with(settings, "event-ca", applied=False)
