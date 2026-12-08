UNKNOWN_LINK = "unknown"
NOCONNECT_LINK = "noconnect"

# Exit codes from the WB service guideline; 2 and 6 are RestartPreventExitStatus in the units.
EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_INVALIDARGUMENT = 2
EXIT_NOTCONFIGURED = 6

DEFAULT_PROVIDER_CONF_FILE = "/etc/wb-cloud-agent.conf"

PRODUCTION_PROVIDER_NAME = "wirenboard.cloud"
PRODUCTION_CLOUD_URL = f"https://{PRODUCTION_PROVIDER_NAME}"
PROVIDERS_CONF_DIR = "/etc/wb-cloud-agent/providers"

# the ATECC chip sits on another I2C bus on WB6 than on WB7/WB8
DEVICE_TREE_COMPATIBLE_PATH = "/proc/device-tree/compatible"
WB6_DEVICE_TREE_COMPATIBLE = "contactless,imx6ul-wirenboard60"
ENGINE_KEY_PATTERN = r"ATECCx08:00:.."
WB6_ENGINE_KEY_PREFIX = "ATECCx08:00:04"
DEFAULT_ENGINE_KEY_PREFIX = "ATECCx08:00:02"

APP_DATA_DIR = "/var/lib/wb-cloud-agent"
APP_DATA_PROVIDERS_DIR = f"{APP_DATA_DIR}/providers"

CLOUD_AGENT_URL_POSTFIX = "/api-agent/v1/"

ASSISTANT_USER = "wb-cloud-assistant"
ASSISTANT_HOME = "/nonexistent"
ASSISTANT_GROUPS = ("systemd-journal",)
ASSISTANT_SSH_DIR = f"{APP_DATA_DIR}/assistant"
ASSISTANT_APPLY_LOCK = f"{ASSISTANT_SSH_DIR}/.apply.lock"
ASSISTANT_FIREWALL = "/usr/lib/wb-cloud-agent/assistant-firewall"
ASSISTANT_TRUSTED_CA_KEYS = f"{ASSISTANT_SSH_DIR}/trusted_user_ca_keys"
ASSISTANT_AUTHORIZED_PRINCIPALS = f"{ASSISTANT_SSH_DIR}/authorized_principals"
ASSISTANT_SSHD_CONFIG = "/etc/ssh/sshd_config.d/wb-cloud-agent-assistant.conf"
ASSISTANT_SSHD_SERVICE = "ssh.service"

CLIENT_CERT_ERROR_MSG = (
    "Cert {cert_file} and key {cert_engine_key} "
    "seem to be inconsistent (possibly because of CPU board missmatch)!"
)

UNBIND_CTRL_REQUEST_TIMEOUT = 7

STARTUP_RETRY_MAX_PAUSE_SECONDS = 300

# Metrics collector script template shipped with the package and rendered locally
# for agents that receive only substitution variables from the cloud (not the full script).
METRICS_COLLECTOR_TEMPLATE_PATH = "/usr/lib/wb-cloud-agent/metrics_collector.py.tpl"
METRICS_COLLECTOR_CRYPTO_ENGINE = "ateccx08"
# Variables supplied by the cloud; everything else is filled in by the agent itself.
# Must stay in sync with the backend's build_metrics_collector_vars().
METRICS_TEMPLATE_CLOUD_VARS = (
    "metrics_url",
    "measurement_name",
    "interval_seconds",
    "rpc_timeout_seconds",
    "get_channels_rpc_timeout_seconds",
    "max_records",
    "channel_batch_size",
    "channels_refresh_interval_seconds",
    "catch_up_batch_sleep_seconds",
    "static_refresh_interval",
    "catch_up_max_records",
    "catch_up_sleep_seconds",
    "curl_connect_timeout_seconds",
    "curl_max_time_seconds",
    "send_batch_size",
    "max_request_bytes",
    "send_max_retries",
    "send_rate_limit_retry_delay_seconds",
    "static_retained_topics",
)

# Health monitoring for metrics collector service after update delivery.
# After the script is deployed and the service is restarted, a background daemon
# thread monitors the service for METRICS_HEALTH_CHECK_INTERVAL_S * METRICS_HEALTH_CHECK_COUNT
# seconds. A report is sent to the cloud only when a genuine persistent failure is detected.
METRICS_HEALTH_CHECK_INTERVAL_S = 600  # run a check every 10 minutes
METRICS_HEALTH_CHECK_COUNT = 6  # monitor for 60 minutes total
# Errors per 10-min window to consider that window "bad".
# metrics_collector sleeps 120 s after each error, so max ~5 errors/window;
# threshold 3 means at least 3 consecutive failures (not a one-off glitch).
METRICS_HEALTH_ERROR_WINDOW_THRESHOLD = 3
# Consecutive "bad" windows before sending a report (3 windows = 30 min).
METRICS_HEALTH_CONSECUTIVE_ERROR_WINDOWS = 3
METRICS_HEALTH_JOURNAL_LINES = 1000  # lines to include in the report
METRICS_HEALTH_JOURNAL_MAX_BYTES = 262144  # byte cap on the report log
# Marker text that distinguishes ERROR-level entries from metrics_collector.py.
# The script uses format="%(levelname)s wb-cloud-metrics: ...", so this string
# appears only in genuine ERROR/EXCEPTION calls, not in WARNING or INFO lines.
METRICS_HEALTH_ERROR_MARKER = "ERROR wb-cloud-metrics:"
