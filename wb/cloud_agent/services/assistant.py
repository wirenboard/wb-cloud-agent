import fcntl
import grp
import json
import logging
import os
import pwd
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from wb.cloud_agent.constants import (
    APP_DATA_PROVIDERS_DIR,
    ASSISTANT_APPLY_LOCK,
    ASSISTANT_AUTHORIZED_PRINCIPALS,
    ASSISTANT_FIREWALL,
    ASSISTANT_GROUPS,
    ASSISTANT_HOME,
    ASSISTANT_SSHD_CONFIG,
    ASSISTANT_SSHD_SERVICE,
    ASSISTANT_TRUSTED_CA_KEYS,
    ASSISTANT_USER,
)
from wb.cloud_agent.mqtt import MQTTCloudAgent
from wb.cloud_agent.settings import AppSettings
from wb.cloud_agent.utils import get_ctrl_serial_number, write_to_file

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

ProviderStates = dict[Path, Optional[dict]]


class AssistantSshError(Exception):
    pass


def update_assistant_ssh_ca(settings: AppSettings, payload: dict, _mqtt: MQTTCloudAgent) -> None:
    """Apply this provider's CA keys and principals; the state is saved only once sshd accepts them."""
    keys = _validated(payload.get("caPublicKeys"), PUBLIC_KEY_PATTERN, "CA public key")
    principals = _validated(payload.get("principals"), PRINCIPAL_PATTERN, "principal")
    if keys and not principals:
        raise AssistantSshError("CA public keys came without principals")
    if keys and not _own_principals(principals):
        raise AssistantSshError("None of the principals is the serial number of this controller")

    state = {"ca_public_keys": keys, "principals": principals} if keys else None
    with _apply_lock():
        _apply({settings.assistant_ssh_config: state})
        if state:
            write_to_file(settings.assistant_ssh_config, json.dumps(state, indent=4), 0o600)
        else:
            settings.assistant_ssh_config.unlink(missing_ok=True)


def apply_assistant_ssh_access() -> None:
    """Rebuild the assistant sign-in from the saved states of all providers."""
    with _apply_lock():
        _apply({})


def reapply_assistant_ssh_access() -> None:
    """For provider removal: an sshd failure must not block the unbinding, it is only logged."""
    try:
        apply_assistant_ssh_access()
    except (AssistantSshError, subprocess.SubprocessError, OSError) as exc:
        logging.warning("Cannot update assistant SSH access: %s", exc)


def ensure_assistant_user() -> None:
    """The package creates the user, but after a firmware update /etc/passwd may come without it."""
    try:
        pwd.getpwnam(ASSISTANT_USER)
    except KeyError:
        logging.info("Creating user %s", ASSISTANT_USER)
        _run(
            [
                "adduser",
                "--system",
                "--group",
                "--no-create-home",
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


@contextmanager
def _apply_lock() -> Iterator[None]:
    """Agents of different providers share the sshd files: without a lock the last one drops others' keys."""
    lock_path = Path(ASSISTANT_APPLY_LOCK)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _apply(overrides: ProviderStates) -> None:
    """Bring the key files and the sshd drop-in to the union of the states of all providers.

    A failed enable rolls everything back. A failed disable rolls back only the drop-in: without the key
    files the sign-in is already closed, and a repeated event will try to reload sshd again.
    """
    keys, principals = _collect_providers_state(overrides)
    enable = bool(keys and principals)
    config = Path(ASSISTANT_SSHD_CONFIG)
    desired = {
        Path(ASSISTANT_TRUSTED_CA_KEYS): "".join(f"{key}\n" for key in keys) if enable else None,
        Path(ASSISTANT_AUTHORIZED_PRINCIPALS): (
            "".join(f"{name}\n" for name in principals) if enable else None
        ),
        config: SSHD_CONFIG_TEMPLATE if enable else None,
    }
    current = {path: path.read_text(encoding="utf-8") if path.exists() else None for path in desired}

    if enable:
        if not config.parent.is_dir():
            raise AssistantSshError(f"{config.parent} is missing, sshd does not read drop-in configs")
        ensure_assistant_user()
        _block_assistant_network()

    if desired == current:
        return

    try:
        for path, contents in desired.items():
            _put(path, contents)
        if desired[config] != current[config]:
            _run(["sshd", "-t"])
            _run(["systemctl", "try-reload-or-restart", ASSISTANT_SSHD_SERVICE])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        for path, contents in current.items():
            if enable or path == config:
                _put(path, contents)
        raise AssistantSshError(
            f"sshd rejected the assistant access, previous files restored: {exc}"
        ) from exc

    if not enable and current[config] is not None:
        _terminate_assistant_sessions()
    logging.info("Assistant SSH access %s", "enabled" if enable else "disabled")


def _block_assistant_network() -> None:
    """The unit adds the nftables rule at boot, but it may be gone: without it the sign-in is not enabled."""
    try:
        _run([ASSISTANT_FIREWALL, "block"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise AssistantSshError(f"Cannot block network access of {ASSISTANT_USER}: {exc}") from exc


def _put(path: Path, contents: Optional[str]) -> None:
    if contents is None:
        path.unlink(missing_ok=True)
    else:
        write_to_file(path, contents, 0o644)


def _terminate_assistant_sessions() -> None:
    """Revoked keys leave open assistant sessions and processes alive, so they are killed explicitly."""
    result = subprocess.run(
        ["pkill", "-KILL", "-u", ASSISTANT_USER], check=False, capture_output=True, timeout=COMMAND_TIMEOUT
    )
    if result.returncode not in (0, 1):
        logging.warning("Cannot terminate processes of %s: %s", ASSISTANT_USER, result.stderr.strip())


def _validated(values: object, pattern: re.Pattern, name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_ITEMS:
        raise AssistantSshError(f"Expected a list of at most {MAX_ITEMS} items for {name}")
    for value in values:
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise AssistantSshError(f"Invalid {name}: {value!r}")
    return sorted(set(values))


def _own_principals(principals: list[str]) -> list[str]:
    """A certificate signs in only on this controller: principals other than its serial are dropped."""
    if not principals:
        return []
    serial = get_ctrl_serial_number().upper()
    return [name for name in principals if name.upper() == serial]


def _collect_providers_state(overrides: ProviderStates) -> tuple[list[str], list[str]]:
    states: ProviderStates = {}
    for state_file in sorted(Path(APP_DATA_PROVIDERS_DIR).glob("*/assistant_ssh.json")):
        try:
            states[state_file] = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logging.warning("Ignoring broken assistant SSH state %s: %s", state_file, exc)
    states.update(overrides)

    keys: set[str] = set()
    principals: set[str] = set()
    for state_file, state in states.items():
        if not state:
            continue
        try:
            keys.update(_validated(state.get("ca_public_keys"), PUBLIC_KEY_PATTERN, "CA public key"))
            principals.update(_validated(state.get("principals"), PRINCIPAL_PATTERN, "principal"))
        except (AttributeError, AssistantSshError) as exc:
            logging.warning("Ignoring broken assistant SSH state %s: %s", state_file, exc)
    return sorted(keys), sorted(_own_principals(sorted(principals)))


def _run(command: list[str]) -> None:
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=COMMAND_TIMEOUT)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
