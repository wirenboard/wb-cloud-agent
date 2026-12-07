import grp
import json
import logging
import pwd
import re
import subprocess
from pathlib import Path
from typing import Optional

from wb.cloud_agent.constants import (
    APP_DATA_PROVIDERS_DIR,
    ASSISTANT_AUTHORIZED_PRINCIPALS,
    ASSISTANT_GROUPS,
    ASSISTANT_HOME,
    ASSISTANT_SSHD_CONFIG,
    ASSISTANT_SSHD_SERVICE,
    ASSISTANT_TRUSTED_CA_KEYS,
    ASSISTANT_USER,
)
from wb.cloud_agent.mqtt import MQTTCloudAgent
from wb.cloud_agent.settings import AppSettings
from wb.cloud_agent.utils import write_to_file

PUBLIC_KEY_PATTERN = re.compile(r"[a-z0-9@.-]{1,64} [A-Za-z0-9+/]{16,8192}={0,3}( [!-~][ -~]{0,255})?")
PRINCIPAL_PATTERN = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MAX_ITEMS = 16
COMMAND_TIMEOUT = 60

SSHD_CONFIG_TEMPLATE = f"""# Managed by wb-cloud-agent, do not edit: the file is rewritten by the cloud.
Match User {ASSISTANT_USER}
    TrustedUserCAKeys {ASSISTANT_TRUSTED_CA_KEYS}
    AuthorizedPrincipalsFile {ASSISTANT_AUTHORIZED_PRINCIPALS}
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


class AssistantSshError(Exception):
    pass


def update_assistant_ssh_ca(settings: AppSettings, payload: dict, _mqtt: MQTTCloudAgent) -> None:
    """Сохраняет ключи CA и принципалы этого провайдера и пересобирает вход ассистента по SSH."""
    keys = _validated(payload.get("caPublicKeys"), PUBLIC_KEY_PATTERN, "CA public key")
    principals = _validated(payload.get("principals"), PRINCIPAL_PATTERN, "principal")
    if keys and not principals:
        raise AssistantSshError("CA public keys came without principals")

    if keys:
        state = {"ca_public_keys": keys, "principals": principals}
        write_to_file(settings.assistant_ssh_config, json.dumps(state, indent=4), 0o600)
    else:
        settings.assistant_ssh_config.unlink(missing_ok=True)

    apply_assistant_ssh_access()


def apply_assistant_ssh_access() -> None:
    """Включает вход ассистента в sshd, пока хоть один провайдер прислал ключи CA, иначе выключает его.

    Новый конфиг sshd сначала проверяется `sshd -t`: при ошибке возвращается прежний, а не ломается SSH.
    При выключении файлы ключей удаляются первыми, чтобы вход пропал даже при сбое перезагрузки sshd.
    """
    keys, principals = _collect_providers_state()
    if keys:
        ensure_assistant_user()
        write_to_file(Path(ASSISTANT_TRUSTED_CA_KEYS), "".join(f"{key}\n" for key in keys), 0o644)
        write_to_file(
            Path(ASSISTANT_AUTHORIZED_PRINCIPALS), "".join(f"{name}\n" for name in principals), 0o644
        )
        _switch_sshd_config(SSHD_CONFIG_TEMPLATE)
    else:
        Path(ASSISTANT_TRUSTED_CA_KEYS).unlink(missing_ok=True)
        Path(ASSISTANT_AUTHORIZED_PRINCIPALS).unlink(missing_ok=True)
        _switch_sshd_config(None)


def reapply_assistant_ssh_access() -> None:
    """Для удаления провайдера: сбой sshd не должен мешать отвязке, он только пишется в журнал."""
    try:
        apply_assistant_ssh_access()
    except (AssistantSshError, subprocess.SubprocessError, OSError) as exc:
        logging.warning("Cannot update assistant SSH access: %s", exc)


def ensure_assistant_user() -> None:
    """Пользователь создаётся пакетом, но после обновления прошивки /etc/passwd может прийти без него."""
    try:
        pwd.getpwnam(ASSISTANT_USER)
    except KeyError:
        logging.info("Creating user %s", ASSISTANT_USER)
        _run(
            [
                "adduser",
                "--system",
                "--group",
                "--home",
                ASSISTANT_HOME,
                "--shell",
                "/bin/bash",
                "--gecos",
                "Wiren Board Cloud AI assistant",
                ASSISTANT_USER,
            ]
        )

    for group in ASSISTANT_GROUPS:
        try:
            members = grp.getgrnam(group).gr_mem
        except KeyError:
            continue
        if ASSISTANT_USER not in members:
            _run(["adduser", ASSISTANT_USER, group])


def _validated(values: object, pattern: re.Pattern, name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_ITEMS:
        raise AssistantSshError(f"Expected a list of at most {MAX_ITEMS} items for {name}")
    for value in values:
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise AssistantSshError(f"Invalid {name}: {value!r}")
    return sorted(set(values))


def _collect_providers_state() -> tuple[list[str], list[str]]:
    keys: set[str] = set()
    principals: set[str] = set()
    for state_file in sorted(Path(APP_DATA_PROVIDERS_DIR).glob("*/assistant_ssh.json")):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            keys.update(_validated(state.get("ca_public_keys"), PUBLIC_KEY_PATTERN, "CA public key"))
            principals.update(_validated(state.get("principals"), PRINCIPAL_PATTERN, "principal"))
        except (OSError, ValueError, AttributeError, AssistantSshError) as exc:
            logging.warning("Ignoring broken assistant SSH state %s: %s", state_file, exc)
    return sorted(keys), sorted(principals)


def _switch_sshd_config(contents: Optional[str]) -> None:
    config = Path(ASSISTANT_SSHD_CONFIG)
    previous = config.read_text(encoding="utf-8") if config.exists() else None
    if previous == contents:
        return

    if contents is None:
        config.unlink()
    elif config.parent.is_dir():
        write_to_file(config, contents, 0o644)
    else:
        raise AssistantSshError(f"{config.parent} is missing, sshd does not read drop-in configs")

    try:
        _run(["sshd", "-t"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        if previous is None:
            config.unlink(missing_ok=True)
        else:
            write_to_file(config, previous, 0o644)
        raise AssistantSshError(f"sshd rejected {config}, previous config restored: {exc}") from exc

    _run(["systemctl", "try-reload-or-restart", ASSISTANT_SSHD_SERVICE])
    logging.info("Assistant SSH access %s", "enabled" if contents else "disabled")


def _run(command: list[str]) -> None:
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=COMMAND_TIMEOUT)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
