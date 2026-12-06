"""Settings for the disposable, sequential old/current native rehearsal."""

import json
import os
from pathlib import Path

from django_ray.conf.defaults import DEFAULTS

ROOT = Path(os.environ["DJANGO_RAY_UPGRADE_ROOT"])
CONFIG = json.loads(os.environ["DJANGO_RAY_UPGRADE_CONFIG"])
EXPECTED_RAY_VERSION = CONFIG["expected_ray_version"]
if EXPECTED_RAY_VERSION not in ("2.56.0", "2.58.0", "2.60.0", "2.60.1", "2.61.0"):
    raise ValueError("The native upgrade phase requires a reviewed Ray version")
SECRET_KEY = "disposable-native-upgrade"
USE_TZ = True
INSTALLED_APPS = ["django_ray"]
DATABASES = {"default": CONFIG["database"]}
RUNNER = CONFIG.get("runner", "ray_core")
CRASH_MANAGER = CONFIG.get("crash_manager", False)
WORKER_MODE_PROBE = CONFIG.get("worker_mode_probe", False)
TASKS = {
    "default": {
        "BACKEND": "django_ray.backends.RayTaskBackend",
        "QUEUES": [
            "default",
            *(
                ["qualification-sync", "qualification-core", "qualification-unselected"]
                if WORKER_MODE_PROBE
                else []
            ),
        ],
        "OPTIONS": {"RAY_JOB_ONLY": RUNNER == "ray_job"},
    }
}
DJANGO_RAY = {
    "RUNNER": RUNNER,
    "RAY_ADDRESS": "http://127.0.0.1:8265" if RUNNER == "ray_job" else "auto",
    "DEFAULT_CONCURRENCY": 1,
    "MAX_TASK_ATTEMPTS": 3 if CONFIG.get("legacy_failure_probe", False) else 1,
    "WORKER_HEARTBEAT_SECONDS": 2,
    "MAX_INLINE_INPUT_SIZE_BYTES": 1024,
    "INPUT_STORAGE_BACKEND": "filesystem",
    "INPUT_STORAGE_FILESYSTEM_PATH": str(Path(CONFIG["artifacts"]) / "inputs"),
    "MAX_RESULT_SIZE_BYTES": 1024,
    "RESULT_STORAGE_BACKEND": "filesystem",
    "RESULT_STORAGE_FILESYSTEM_PATH": str(Path(CONFIG["artifacts"]) / "results"),
}
if CRASH_MANAGER:
    DJANGO_RAY["WORKER_LEASE_SECONDS"] = 6
    if RUNNER == "ray_core":
        DJANGO_RAY["STUCK_TASK_TIMEOUT_SECONDS"] = 30
        DJANGO_RAY["TASK_MONITOR_HEARTBEAT_SECONDS"] = 2
if RUNNER == "ray_job":
    DJANGO_RAY.update(
        RUNTIME_ENV_STORAGE_MODE="encrypted",
        RUNTIME_ENV_ENCRYPTION_KEYS={"fixture": (ROOT / "runtime-key").read_text()},
        RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY="fixture",
    )
    DJANGO_RAY["RAY_RUNTIME_ENV"] = {
        "working_dir": str(Path(CONFIG["artifacts"]) / "runtime.zip"),
        "env_vars": {
            "PATH": os.environ["PATH"],
            "DJANGO_SETTINGS_MODULE": "qualification.upgrade.native_settings",
            "DJANGO_RAY_UPGRADE_ROOT": str(ROOT),
            "DJANGO_RAY_UPGRADE_CONFIG": os.environ["DJANGO_RAY_UPGRADE_CONFIG"],
            "PYTHONPATH": os.environ["PYTHONPATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "QUALIFICATION_RUNTIME_MARKER": "delivered",
        },
    }

# The installed 0.5 baseline needs its historical opt-in. The candidate must
# qualify its actual package default and rejects this retired setting.

if "WORKFLOW_PROGRESS_SCHEMA_V3_PILOT" in DEFAULTS:
    DJANGO_RAY["WORKFLOW_PROGRESS_SCHEMA_V3_PILOT"] = True
if "ALLOWED_CALLABLE_MODULES" in DEFAULTS:
    DJANGO_RAY["ALLOWED_CALLABLE_MODULES"] = ["qualification.upgrade"]
