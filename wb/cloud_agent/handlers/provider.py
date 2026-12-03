import logging

from wb.cloud_agent.constants import UNKNOWN_LINK
from wb.cloud_agent.mqtt import MQTTCloudAgent
from wb.cloud_agent.services.activation import write_activation_link
from wb.cloud_agent.services.assistant import reapply_assistant_ssh_access
from wb.cloud_agent.services.metrics import stop_metrics_health_monitor
from wb.cloud_agent.settings import AppSettings
from wb.cloud_agent.utils import try_stop_and_disable_service


def unbind_provider(settings: AppSettings, _: dict, mqtt: MQTTCloudAgent) -> None:
    """Stop cloud access and clear provider runtime state while keeping its identity."""
    logging.debug("Unbinding provider: %s", settings.provider_name)

    stop_metrics_health_monitor(settings.provider_name)
    try_stop_and_disable_service(settings.frp_service)
    try_stop_and_disable_service(settings.metrics_service)

    for runtime_file in settings.runtime_files:
        runtime_file.unlink(missing_ok=True)
    reapply_assistant_ssh_access()

    write_activation_link(settings, UNKNOWN_LINK, mqtt)
    logging.info("Provider %s successfully unbound", settings.provider_name)
