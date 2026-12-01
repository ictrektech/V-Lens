"""Container entrypoint of the ocr-vllm image (PaddleOCR-VL on vLLM).

The image ships the vLLM runtime only: the weights live in the platform model
hub, shared through the ``/modelhub`` mount. On a fresh device nobody has
pulled the model yet, so the server would fail to start. This wrapper closes
that gap the same way Image Studio does: ask the model hub to pull the
repository, wait for the export to appear, then hand the process over to
``vllm serve``.

The check is idempotent: once ``current/model.safetensors`` exists the download
step is skipped entirely, so restarts and upgrades never re-pull.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Tuple

import httpx

DEFAULT_MODEL_HUB_API_URL = "http://v-scheduler-model-hub:6005"
DEFAULT_MODEL_ID = "PaddlePaddle/PaddleOCR-VL-1.5"
DEFAULT_SERVED_MODEL_NAME = "PaddleOCR-VL-1.5"

WEIGHT_FILE = "model.safetensors"
POLL_SECONDS = 10.0
PULL_TIMEOUT_SECONDS = 2 * 60 * 60
HTTP_TIMEOUT_SECONDS = 30.0

ACTIVE_PHASES = {"PENDING", "DOWNLOADING", "VERIFYING"}

logger = logging.getLogger("ocr-vllm-entrypoint")


def model_hub_api_url() -> str:
    value = os.environ.get("MODEL_HUB_API_URL") or DEFAULT_MODEL_HUB_API_URL
    return value.strip().rstrip("/")


def model_id() -> str:
    value = os.environ.get("MODEL_ID") or DEFAULT_MODEL_ID
    return value.strip().strip("/").removeprefix("ms://")


def served_model_name() -> str:
    value = os.environ.get("SERVED_MODEL_NAME") or DEFAULT_SERVED_MODEL_NAME
    return value.strip() or DEFAULT_SERVED_MODEL_NAME


def export_path() -> Path:
    """Directory that must contain the weights before vLLM may start."""
    explicit = (os.environ.get("EXPORT_PATH") or "").strip()
    if explicit:
        return Path(explicit)
    return Path("/modelhub/export/ms") / model_id() / "current"


def weights_file(export: Path) -> Path:
    return export / WEIGHT_FILE


def is_provisioned(export: Path) -> bool:
    path = weights_file(export)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _task_model_match(task_model_id: str, wanted: str) -> bool:
    """Only ModelScope tasks for this repository count.

    The hub keeps one task per source, so a failed ``hf://`` attempt for the
    same repository must not abort the ``ms://`` download.
    """
    return task_model_id == f"ms://{wanted}"


def pull_state(client: httpx.Client, api_url: str, wanted: str) -> Tuple[int, int]:
    """Count this repository's active and failed ModelScope download tasks."""
    response = client.get(f"{api_url}/api/v1/tasks")
    response.raise_for_status()
    active = failed = 0
    for task in response.json() or []:
        if not isinstance(task, dict):
            continue
        if not _task_model_match(str(task.get("model_id") or ""), wanted):
            continue
        phase = str(task.get("phase") or "").upper()
        if phase in ACTIVE_PHASES:
            active += 1
        elif phase == "FAILED":
            failed += 1
    return active, failed


def submit_pull(client: httpx.Client, api_url: str, wanted: str) -> bool:
    """Queue the pull. 409 means someone (or a previous boot) already did."""
    payload: dict[str, Any] = {
        "source": "ms",
        "model_id": wanted,
        "name": wanted,
        "force": False,
        "files": None,
    }
    response = client.post(f"{api_url}/api/v1/models/pull", json=payload)
    if response.status_code in (200, 201):
        try:
            detail = json.dumps(response.json(), ensure_ascii=False)
        except ValueError:
            detail = response.text[:200]
        logger.info("model hub accepted the pull task: %s", detail)
        return True
    if response.status_code == 409:
        logger.info(
            "model hub already has this model queued or ready (409: %s)",
            response.text[:200],
        )
        return True
    logger.warning(
        "model hub rejected the pull: HTTP %s %s",
        response.status_code,
        response.text[:200],
    )
    return False


def provision(
    client: httpx.Client,
    api_url: str,
    wanted: str,
    export: Path,
    timeout: float = PULL_TIMEOUT_SECONDS,
    interval: float = POLL_SECONDS,
    clock=time.monotonic,
    sleep=time.sleep,
) -> bool:
    """Ensure the weights exist, tolerating a model hub that is still starting."""
    if is_provisioned(export):
        return True

    deadline = clock() + timeout
    submitted = False
    while clock() < deadline:
        if is_provisioned(export):
            logger.info("weights are available at %s", export)
            return True
        try:
            if not submitted:
                submitted = submit_pull(client, api_url, wanted)
            else:
                active, failed = pull_state(client, api_url, wanted)
                if not active and failed:
                    logger.error(
                        "model hub reported a failed download for %s; exiting so "
                        "the container restart retries",
                        wanted,
                    )
                    return False
        except Exception as error:  # noqa: BLE001 - hub may still be booting
            logger.warning("model hub request failed (%s); retrying", error)
            submitted = False
        sleep(interval)

    logger.error(
        "timed out after %ss waiting for %s; exiting so the container restart "
        "retries",
        int(timeout),
        export,
    )
    return False


def serve_command(export: Path) -> list[str]:
    return [
        "vllm",
        "serve",
        "--model",
        str(export),
        "--served-model-name",
        served_model_name(),
        "--trust-remote-code",
        "--gpu-memory-utilization",
        "0.45",
        "--max-model-len",
        "32768",
    ]


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    api_url = model_hub_api_url()
    wanted = model_id()
    export = export_path()

    if is_provisioned(export):
        logger.info("weights already present at %s; skipping the download", export)
    else:
        logger.info(
            "weights missing at %s; asking model hub %s for ms://%s",
            export,
            api_url,
            wanted,
        )
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            if not provision(client, api_url, wanted, export):
                return 1

    command = serve_command(export)
    logger.info("starting %s", " ".join(command))
    os.execvp(command[0], command)
    return 1


if __name__ == "__main__":
    sys.exit(main())
