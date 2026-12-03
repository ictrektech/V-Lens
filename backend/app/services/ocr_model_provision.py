"""Provision the OCR vision-language model into the platform ollama runtime.

The GPU profile ships no inference image: OCR is served by the ollama instance
V-Scheduler already runs on every device. This module makes deployment
self-configuring, the same way :mod:`app.services.ocr_service` registers the
catalog entry — no human step per device:

1. if ollama already serves the model, stop (restarts never re-upload);
2. otherwise ask the platform model hub for the GGUF repository;
3. wait for the export, then hand the weights to ollama: upload each GGUF as a
   blob and create the model from those digests.

Ollama's create API only accepts blob digests (absolute paths are rejected),
so the app reads the files from the shared model storage mounted read-only at
``/modelhub`` and streams them to the runtime.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

# Progress of the one-time provisioning, read by the UI so a first login is told
# why results may be temporarily weaker than usual.
_STATE: Dict[str, Any] = {
    "state": "disabled",  # disabled | waiting | provisioning | ready | failed
    "repository": "",
    "model": "",
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "message": "",
}


_provision_lock = threading.Lock()
_provision_thread: threading.Thread | None = None


def snapshot() -> Dict[str, Any]:
    return dict(_STATE)


# One import at a time: a retried transfer completion must not start a second
# 1.9 GB ollama import while the first is still running.
_IMPORT_LOCK = threading.Lock()


def _update(**fields: Any) -> None:
    _STATE.update(fields)


DEFAULT_OLLAMA_API_URL = "http://v-scheduler-ollama:11434"
DEFAULT_MODEL_HUB_URL = "http://v-scheduler-model-hub:6005"
DEFAULT_MODEL_NAME = "paddleocr-vl"
DEFAULT_WORKER_MODEL_REPO = "megemini/PaddleOCR-VL-GGUF"
DEFAULT_SHARED_ROOT = "/modelhub"

POLL_SECONDS = 10.0
HTTP_TIMEOUT_SECONDS = 30.0
# Weights are ~1.9 GB: hashing, uploading and importing all take a while.
BLOB_TIMEOUT_SECONDS = 1800.0
CREATE_TIMEOUT_SECONDS = 600.0


def ollama_api_url(settings) -> str:
    return (settings.ocr_ollama_api_url or DEFAULT_OLLAMA_API_URL).strip().rstrip("/")


def model_hub_url(settings) -> str:
    return (settings.ocr_model_hub_url or DEFAULT_MODEL_HUB_URL).strip().rstrip("/")


def model_name(settings) -> str:
    return (settings.ocr_model_name or DEFAULT_MODEL_NAME).strip() or DEFAULT_MODEL_NAME


def model_repository(settings) -> str:
    return (settings.ocr_model_repo or "").strip().strip("/")


def shared_root(settings) -> Path:
    return Path(settings.ocr_model_shared_root or DEFAULT_SHARED_ROOT)


def model_source_url(settings) -> str:
    return (getattr(settings, "v_lens_worker_model_source_url", "") or "").strip().rstrip("/")


def model_source_key(settings) -> str:
    return (getattr(settings, "v_lens_worker_endpoint_key", "") or "").strip()


def cache_root(settings) -> Path:
    return Path(
        getattr(settings, "ocr_model_cache_root", "") or "/root/.ollama/v-lens-models"
    )


def download_files(
    client: httpx.Client,
    settings,
    files: Iterable[Dict[str, Any]],
    repository: str,
) -> Tuple[bool, Path]:
    """Copy the selected GGUFs from the main V-Lens when no shared mount exists.

    The branch container created by V-Scheduler has no NFS mount, so the main
    node (which does have /modelhub) streams the two files over the internal
    network. The cache is local to the worker and survives only with a volume.
    """
    source = model_source_url(settings)
    if not source:
        return False, cache_root(settings)
    root = cache_root(settings)
    export = root / "export" / "ms" / repository / "current"
    headers = {}
    key = model_source_key(settings)
    if key:
        headers["X-V-Lens-Worker-Key"] = key
    main, projector = pick_ggufs(files)
    for entry in filter(None, (main, projector)):
        relative = str(entry.get("path") or "")
        expected = int(entry.get("size") or 0)
        if not relative:
            continue
        destination = export / relative
        if destination.is_file() and (
            not expected or destination.stat().st_size == expected
        ):
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        url = (
            f"{source}/api/nodes/model-files/"
            f"{quote(repository, safe='/')}/{quote(relative, safe='/')}"
        )
        temporary = destination.with_suffix(destination.suffix + ".part")
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            with temporary.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 1024):
                    handle.write(chunk)
        temporary.replace(destination)
        if expected and destination.stat().st_size != expected:
            logger.warning("downloaded %s has an unexpected size", relative)
            return False, root
        logger.info("downloaded %s (%s bytes)", relative, destination.stat().st_size)
    return True, root


def _base_name(tag: str) -> str:
    return tag.split(":", 1)[0]


def model_present(client: httpx.Client, base_url: str, wanted: str) -> bool:
    """True when ollama already serves the model (idempotency check)."""
    response = client.get(f"{base_url}/api/tags")
    response.raise_for_status()
    for entry in (response.json() or {}).get("models") or []:
        if _base_name(str(entry.get("name") or "")) == wanted:
            return True
    return False


def submit_pull(client: httpx.Client, hub_url: str, repository: str) -> bool:
    """Queue the repository on the model hub. 409 means it is already queued."""
    payload: Dict[str, Any] = {
        "source": "ms",
        "model_id": repository,
        "name": repository,
        "force": False,
        "files": None,
    }
    response = client.post(f"{hub_url}/api/v1/models/pull", json=payload)
    if response.status_code in (200, 201):
        logger.info("model hub accepted the pull for ms://%s", repository)
        return True
    if response.status_code == 409:
        logger.info("model hub already has ms://%s queued or ready", repository)
        return True
    logger.warning(
        "model hub rejected the pull for ms://%s: HTTP %s %s",
        repository,
        response.status_code,
        response.text[:200],
    )
    return False


def task_progress(client: httpx.Client, hub_url: str, repository: str) -> Tuple[int, int]:
    """Bytes downloaded so far for this repository, for the first-login banner."""
    response = client.get(f"{hub_url}/api/v1/tasks")
    if response.status_code != 200:
        return 0, 0
    for row in response.json() or []:
        if repository in str((row or {}).get("model_id") or ""):
            # The hub reports bytes_received/bytes_total; older builds used the
            # downloaded_bytes/total_bytes names, so accept either.
            return (
                int(row.get("bytes_received") or row.get("downloaded_bytes") or 0),
                int(row.get("bytes_total") or row.get("total_bytes") or 0),
            )
    return 0, 0


def list_files(client: httpx.Client, hub_url: str, repository: str) -> list:
    """Files of the exported repository, relative to its ``current`` directory."""
    response = client.get(
        f"{hub_url}/api/v1/models/files", params={"model_id": f"ms://{repository}"}
    )
    if response.status_code != 200:
        return []
    payload = response.json() or {}
    files = payload.get("files")
    return files if isinstance(files, list) else []


def pick_ggufs(
    files: Iterable[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Split the export into the main weights and the vision projector.

    A GGUF repository can hold extra quantizations; the main model is the
    largest ``.gguf`` that is not the mmproj, picked by size rather than by
    name so an unusual file name cannot silently select the wrong weights.
    """
    ggufs = [
        entry
        for entry in files
        if isinstance(entry, dict) and str(entry.get("path") or "").lower().endswith(".gguf")
    ]
    projector = next(
        (entry for entry in ggufs if "mmproj" in str(entry.get("path") or "").lower()),
        None,
    )
    candidates = [entry for entry in ggufs if entry is not projector]
    main = max(candidates, key=lambda entry: int(entry.get("size") or 0)) if candidates else None
    return main, projector


def local_files(root: Path, repository: str) -> list[Dict[str, Any]]:
    """GGUF files already exported on the shared model volume.

    Worker nodes may have no model-hub service; in that case the shared export
    is mounted read-only and can be imported directly.
    """
    export = root / "export" / "ms" / repository / "current"
    if not export.is_dir():
        return []
    rows: list[Dict[str, Any]] = []
    for path in export.rglob("*.gguf"):
        if path.is_file():
            rows.append(
                {"path": path.relative_to(export).as_posix(), "size": path.stat().st_size}
            )
    return rows


def file_digest(path: Path) -> str:
    """``sha256:<hex>`` of a file, the only reference ollama accepts."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def blob_present(client: httpx.Client, base_url: str, digest: str) -> bool:
    response = client.head(f"{base_url}/api/blobs/{digest}")
    return response.status_code == 200


def _file_chunks(path: Path):
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                return
            yield chunk


def upload_blob(client: httpx.Client, base_url: str, digest: str, path: Path) -> bool:
    """Stream one GGUF into the runtime's blob store (skipped when present).

    The weights are 1.9 GB; reading the file into memory would OOM a Jetson.
    """
    if blob_present(client, base_url, digest):
        logger.info("ollama already holds blob %s", digest[:19])
        return True
    response = client.post(
        f"{base_url}/api/blobs/{digest}",
        content=_file_chunks(path),
        timeout=BLOB_TIMEOUT_SECONDS,
    )
    if response.status_code not in (200, 201):
        logger.warning(
            "ollama rejected blob %s: HTTP %s %s",
            digest[:19],
            response.status_code,
            response.text[:200],
        )
        return False
    return True


def create_model(
    client: httpx.Client, base_url: str, name: str, layers: Dict[str, str]
) -> bool:
    """Register the uploaded blobs as an ollama model."""
    response = client.post(
        f"{base_url}/api/create",
        json={"model": name, "files": layers, "stream": False},
        timeout=CREATE_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        logger.warning(
            "ollama create for %s failed: HTTP %s %s",
            name,
            response.status_code,
            response.text[:200],
        )
        return False
    try:
        error = str((response.json() or {}).get("error") or "")
    except ValueError:
        error = ""
    if error:
        logger.warning("ollama create for %s failed: %s", name, error)
        return False
    logger.info("registered ollama model %s", name)
    return True


def import_paths(
    client: httpx.Client,
    base_url: str,
    name: str,
    files: Iterable[Tuple[Path, str]],
) -> bool:
    """Import explicit GGUF files, e.g. ones a branch worker just received."""
    layers: Dict[str, str] = {}
    for path, _file_id in files:
        if not path.is_file():
            return False
        digest = file_digest(path)
        if not upload_blob(client, base_url, digest, path):
            return False
        layers[path.name] = digest
    return bool(layers) and create_model(client, base_url, name, layers)


def import_files(
    client: httpx.Client,
    base_url: str,
    name: str,
    files: Iterable[Dict[str, Any]],
    root: Path,
    repository: str,
) -> bool:
    """Import GGUF files already present under the shared export."""
    main, projector = pick_ggufs(files)
    if not main:
        return False
    export = root / "export" / "ms" / repository / "current"
    selected = [
        (export / str(entry["path"]), "")
        for entry in filter(None, (main, projector))
    ]
    return import_paths(client, base_url, name, selected)


def import_transferred(settings, paths: Dict[str, Path]) -> bool:
    """Import weights the scheduler pushed into this worker, then mark ready.

    Runs on the worker; the main node keeps polling ``/health`` until
    ``model_ready`` flips, so a slow ollama import never blocks the transfer
    receipt. Retries cover the race where the transfer lands before the
    bundled ollama finished starting.
    """
    if not _IMPORT_LOCK.acquire(blocking=False):
        logger.info("a pushed OCR weight import is already running")
        return False
    try:
        base_url = ollama_api_url(settings)
        name = model_name(settings)
        # The worker's bundled ollama starts next to uvicorn; the first attempt
        # can race it, so allow up to a minute before giving up.
        for attempt in range(6):
            try:
                with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    if model_present(client, base_url, name):
                        _update(state="ready", message="")
                        return True
                    _update(
                        state="provisioning",
                        model=name,
                        message="正在导入主节点推送的 OCR 模型",
                    )
                    if import_paths(
                        client,
                        base_url,
                        name,
                        [(path, file_id) for file_id, path in paths.items()],
                    ):
                        _update(state="ready", message="")
                        return True
            except Exception as error:  # noqa: BLE001 - retried below
                logger.warning(
                    "pushed OCR weight import failed (attempt %s): %s",
                    attempt + 1,
                    error,
                )
            _update(state="provisioning", model=name, message="OCR 模型导入失败，正在重试")
            time.sleep(10)
        _update(state="failed", model=name, message="OCR 模型导入失败")
        return False
    finally:
        _IMPORT_LOCK.release()


def transport(settings) -> str:
    """Weight source: "push" (scheduler channel) or "pull" (model hub)."""
    return (getattr(settings, "ocr_model_transport", "") or "pull").strip().lower()


def provision(
    client: httpx.Client,
    settings,
    timeout: Optional[float] = None,
    interval: float = POLL_SECONDS,
    clock=time.monotonic,
    sleep=time.sleep,
) -> bool:
    """Make the model available to ollama, waiting for the hub when needed."""
    base_url = ollama_api_url(settings)
    hub_url = model_hub_url(settings)
    repository = model_repository(settings)
    name = model_name(settings)
    root = shared_root(settings)
    if not repository:
        logger.info("OCR model provisioning is not configured; skipping")
        _update(state="disabled", repository="", model=name)
        return False

    try:
        already_loaded = model_present(client, base_url, name)
    except httpx.HTTPError:
        already_loaded = False
    if already_loaded:
        logger.info("ollama already serves %s; provisioning skipped", name)
        _update(state="ready", repository=repository, model=name)
        return True

    _update(
        state="provisioning",
        repository=repository,
        model=name,
        downloaded_bytes=0,
        total_bytes=0,
        message="",
    )

    # Shared-volume fast path: a worker node can import the already-exported
    # GGUF files without any model-hub service.
    shared = local_files(root, repository)
    if shared:
        _update(message="正在从共享盘导入 OCR 模型")
        try:
            if import_files(client, base_url, name, shared, root, repository):
                _update(state="ready", message="", downloaded_bytes=0, total_bytes=0)
                logger.info("imported %s from the shared model volume", name)
                return True
        except Exception as error:  # noqa: BLE001 - fall back to the hub
            logger.warning("shared-volume OCR import failed (%s); trying model hub", error)

    if transport(settings) == "push":
        # Reuse a Scheduler-provided export if it arrives after the worker.
        # Workers without an export wait for the Scheduler transfer channel.
        _update(state="waiting", message="等待 Model Hub 权重或 V-Scheduler 传输")
        limit = settings.ocr_model_pull_timeout_seconds if timeout is None else timeout
        deadline = clock() + limit
        while root.is_dir() and clock() < deadline:
            try:
                shared = local_files(root, repository)
                if model_present(client, base_url, name) or (
                    shared and import_files(client, base_url, name, shared, root, repository)
                ):
                    _update(state="ready", message="")
                    return True
            except httpx.HTTPError:
                pass
            sleep(interval)
        return False

    # No shared mount (the usual V-Scheduler backend container): copy the two
    # GGUFs from the main V-Lens, then import them from the worker-local cache.
    if model_source_url(settings):
        files = list_files(client, hub_url, repository)
        if files:
            try:
                _update(message="正在从主节点复制 OCR 模型")
                copied, import_root = download_files(
                    client, settings, files, repository
                )
                if copied and import_files(
                    client, base_url, name, files, import_root, repository
                ):
                    _update(
                        state="ready",
                        message="",
                        downloaded_bytes=0,
                        total_bytes=0,
                    )
                    logger.info("imported %s from the main-node copy", name)
                    return True
            except Exception as error:  # noqa: BLE001 - fall back to the hub path
                logger.warning("main-node OCR copy failed (%s); trying model hub", error)

    limit = settings.ocr_model_pull_timeout_seconds if timeout is None else timeout
    deadline = clock() + limit
    submitted = False
    while clock() < deadline:
        try:
            # The Scheduler's local or NFS export can populate after startup.
            # Read its mounted files even when the node cannot reach a hub API.
            shared = local_files(root, repository)
            if shared and import_files(client, base_url, name, shared, root, repository):
                _update(state="ready", message="")
                return True
            if not submitted:
                submitted = submit_pull(client, hub_url, repository)
            downloaded, total = task_progress(client, hub_url, repository)
            _update(downloaded_bytes=downloaded, total_bytes=total)
            files = list_files(client, hub_url, repository)
            main, projector = pick_ggufs(files)
            if main:
                export = root / "export" / "ms" / repository / "current"
                layers: Dict[str, str] = {}
                ready = True
                for entry in filter(None, (main, projector)):
                    path = export / str(entry["path"])
                    if not path.is_file():
                        ready = False
                        break
                    digest = file_digest(path)
                    if not upload_blob(client, base_url, digest, path):
                        ready = False
                        break
                    layers[path.name] = digest
                if ready and layers and create_model(client, base_url, name, layers):
                    _update(state="ready", downloaded_bytes=total, total_bytes=total)
                    return True
        except Exception as error:  # noqa: BLE001 - hub/ollama may still be booting
            logger.warning("OCR model provisioning request failed (%s); retrying", error)
            submitted = False
        sleep(interval)

    logger.error(
        "gave up waiting for ms://%s to reach ollama after %ss", repository, int(limit)
    )
    _update(state="failed", message="等待模型下载超时")
    return False


def schedule_model_provisioning(settings) -> None:
    """Provision in the background so a slow download never blocks startup."""
    global _provision_thread
    with _provision_lock:
        if _provision_thread is not None and _provision_thread.is_alive():
            return
        if not model_repository(settings):
            _update(state="disabled", repository="", model=model_name(settings))
            return
        _update(
            state="provisioning",
            repository=model_repository(settings),
            model=model_name(settings),
            downloaded_bytes=0,
            total_bytes=0,
            message="",
        )
        _provision_thread = threading.Thread(target=_provision_safely, args=(settings,), daemon=True)
        _provision_thread.start()


def _provision_safely(settings) -> None:
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            provision(client, settings)
    except Exception as error:  # noqa: BLE001 - never take the app down
        logger.warning("OCR model provisioning aborted: %s", error)
        _update(state="failed", message="准备 OCR 模型失败")
