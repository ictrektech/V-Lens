import os
from functools import lru_cache
from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_PRESETS,
    resolve_provider_id,
)


def get_env_file_path() -> str:
    """Return the configured .env file path (defaults to '.env')."""
    return os.getenv("INVOICE_ENV_FILE") or ".env"


ENV_FILE = get_env_file_path()


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@db:5432/invoice_db"

    # LLM Provider Configuration
    # Supported canonical providers:
    # openai, anthropic, google, qwen, deepseek, zhipu, kimi, doubao, siliconflow, openrouter, openai_compatible
    # Legacy aliases (gemini, claude, custom, etc.) are resolved automatically.
    llm_provider: str = ""  # Active provider (empty = not configured)

    # Explicit vision override; None = infer from preset/model defaults
    llm_supports_vision: Optional[bool] = None

    # Optional admin token for /api/settings/llm/configure
    llm_config_token: str = ""

    # OpenAI
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = ""  # Custom base URL (empty = official https://api.openai.com/v1)

    # Anthropic (Claude)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-20250514"
    anthropic_base_url: str = "https://api.anthropic.com/v1"

    # Google (Gemini via official OpenAI-compatible endpoint)
    google_api_key: str = ""
    google_model: str = "gemini-2.5-flash"
    google_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"

    # Qwen (Alibaba DashScope)
    qwen_api_key: str = ""
    qwen_model: str = "qwen-vl-plus"
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # DeepSeek
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-chat"
    deepseek_base_url: str = "https://api.deepseek.com/v1"

    # Zhipu (GLM)
    zhipu_api_key: str = ""
    zhipu_model: str = "glm-4v-plus"
    zhipu_base_url: str = "https://open.bigmodel.cn/api/paas/v4"

    # Kimi / Moonshot
    kimi_api_key: str = ""
    kimi_model: str = "moonshot-v1-8k-vision-preview"
    kimi_base_url: str = "https://api.moonshot.cn/v1"

    # Doubao (Volcengine Ark)
    doubao_api_key: str = ""
    doubao_model: str = "doubao-1-5-vision-pro-32k-250115"
    doubao_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"

    # SiliconFlow
    siliconflow_api_key: str = ""
    siliconflow_model: str = "Qwen/Qwen2.5-VL-72B-Instruct"
    siliconflow_base_url: str = "https://api.siliconflow.cn/v1"

    # OpenRouter
    openrouter_api_key: str = ""
    openrouter_model: str = "openai/gpt-4o-mini"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Custom OpenAI-compatible / Aggregator endpoint
    openai_compatible_api_key: str = ""
    openai_compatible_model: str = ""
    openai_compatible_base_url: str = ""

    # File upload
    max_file_size: int = 10 * 1024 * 1024  # 10MB
    allowed_extensions: list[str] = ["pdf", "jpg", "jpeg", "png"]

    # Reimbursement bundle export safety limits
    reimbursement_export_max_items: int = 200
    reimbursement_export_max_bytes: int = 200 * 1024 * 1024  # 200MB

    # Parallel processing settings
    # Separate pools for OCR and LLM to maximize throughput
    # OCR is CPU-bound (image processing), limit based on available cores
    # LLM is I/O-bound (API calls), can handle more concurrent requests
    ocr_max_workers: int = 8   # CPU-bound: ~2x typical core count
    llm_max_workers: int = 15  # I/O-bound: limited by API rate limits

    # Empty keeps the in-process PaddleOCR backend. Set to the base URL of a
    # compatible OCR service (e.g. http://127.0.0.1:18100) to use it instead.
    ocr_service_url: str = ""

    # Total OCR attempts per document (first run plus upgrades). Raise to 3 to
    # let a witness-driven document escalation run after a page-level upgrade.
    ocr_auto_max_attempts: int = 2

    # App
    debug: bool = True

    # Deployment mode. False keeps standalone/local behaviour, including the
    # localhost CORS rules used by the Vite dev server. The VOS app package
    # sets VOS_MODE=true and serves same-origin through the VOS gateway.
    vos_mode: bool = False

    # VOS identity. VOS_OIDC_USERINFO_URL wins; otherwise the URL is derived from
    # the host gateway IP/port that VOS injects into the container. The final
    # fallback matches v-office / v-harness for the default VOS bridge network.
    vos_oidc_userinfo_url: str = ""
    vos_host_gw_ip: str = ""
    vos_api_gw_port_internal: str = ""

    # V-Scheduler gateway used for LLM parsing when VOS_MODE is on. The caller's
    # VOS access token is the bearer credential; no key is stored here.
    v_scheduler_base_url: str = "http://v-scheduler:8080/v1"
    v_scheduler_model: str = "auto"

    # OCR model served through the V-Scheduler unified OCR API (POST /v1/ocr).
    # The image bundles PaddleOCR weights and exposes a paddleocr-protocol
    # endpoint; at startup the app registers that endpoint in the V-Scheduler
    # catalog with the platform-injected admin token (manual/v-lens-ocr), so
    # this model exists on any device without manual steps.
    v_scheduler_ocr_model: str = "manual/v-lens-ocr"

    # Base URL of the built-in OCR endpoint that gets registered into the
    # V-Scheduler catalog (the app container's vos_default DNS alias).
    v_scheduler_ocr_upstream_url: str = "http://v-lens:18080"

    # Protocol of that endpoint: "paddleocr" for the bundled PaddleOCR server
    # (pixel polygons) or "openai" for the GPU vision-language model.
    v_scheduler_ocr_protocol: str = "paddleocr"

    # A selected worker registers its own catalog model
    # (manual/paddleocr-vl-<deployment>) and this override names it. Keeping the
    # default model untouched means clearing the override restores built-in OCR
    # without remembering another value.
    v_scheduler_ocr_override_model: str = ""
    # Deployment currently serving OCR; used to clear the selection when that
    # node is stopped or removed.
    v_lens_ocr_deployment_id: str = ""

    # Dedicated OCR worker images managed from the admin-only node page.
    # Packaged images are the scheduler's normal deployment source. A manual
    # image remains available to installations with no published catalog.
    v_lens_worker_app_id: str = "com.ictrek.v-lens"
    v_lens_worker_mode: str = "v-lens-worker-v1"
    v_lens_worker_image: str = ""
    v_lens_worker_images: str = ""
    v_lens_packaged_worker_images: str = ""
    v_lens_worker_endpoint_key: str = ""
    v_lens_scheduler_service_token: str = ""
    # Reachable from the branch node's worker container. When set, the worker
    # pulls the OCR model from this Model Hub instead of requiring /modelhub.
    v_lens_worker_model_hub_url: str = ""
    # Optional host path bind-mounted into the worker at /modelhub.
    v_lens_worker_model_root: str = ""
    # Main V-Lens URL reachable from the worker; used to copy weights when the
    # branch container has no shared model mount.
    v_lens_worker_model_source_url: str = ""
    # Writable cache inside the worker for downloaded GGUF files.
    ocr_model_cache_root: str = "/root/.ollama/v-lens-models"
    # How a worker gets its weights. "pull" asks a model hub from the worker;
    # "push" waits for the main node to stream them over the scheduler weight
    # channel. Branch nodes use push: the model hub lives on the main device and
    # is not reachable from another machine.
    ocr_model_transport: str = "pull"
    # Worker: directory the scheduler weight channel writes verified GGUF files
    # into. Every backend deployment gets a persistent /data volume.
    ocr_weight_transfer_root: str = "/data/weight-transfers"
    # Main node: sha256 cache keyed by path/size/mtime so pushing 1.9 GB again
    # does not re-hash the files on every deploy.
    ocr_weight_digest_cache: str = "/data/weight-digests.json"
    # Main node: how long to wait for pushed weights to appear in the worker.
    v_lens_worker_model_wait_seconds: int = 600

    # GPU profile serves OCR from the ollama runtime V-Scheduler already runs.
    # On first start the app asks the model hub for the GGUF repository and
    # registers the weights in ollama, so no device needs a manual step.
    # Empty `ocr_model_repo` keeps the feature off (CPU profiles do not use it).
    ocr_ollama_api_url: str = "http://v-scheduler-ollama:11434"
    ocr_model_hub_url: str = "http://v-scheduler-model-hub:6005"
    ocr_model_repo: str = ""
    ocr_model_name: str = "paddleocr-vl"
    # Read-only view of the shared model storage inside this container; the app
    # streams the GGUF blobs to ollama because its create API rejects paths.
    ocr_model_shared_root: str = "/modelhub"
    ocr_model_pull_timeout_seconds: int = 7200

    def get_vos_userinfo_url(self) -> str:
        if self.vos_oidc_userinfo_url.strip():
            return self.vos_oidc_userinfo_url.strip()
        if self.vos_host_gw_ip.strip() and self.vos_api_gw_port_internal.strip():
            return (
                f"http://{self.vos_host_gw_ip.strip()}:"
                f"{self.vos_api_gw_port_internal.strip()}/v1000/oauth2/userinfo"
            )
        return "http://172.17.0.1:8105/v1000/oauth2/userinfo"

    def ocr_uses_v_scheduler(self) -> bool:
        """Route OCR through the V-Scheduler unified OCR API when on VOS.

        An explicit OCR_SERVICE_URL keeps precedence: it is an operator's
        direct choice of a compatible serving endpoint.
        """
        if self.ocr_service_url.strip():
            return False
        model = (
            self.v_scheduler_ocr_override_model or self.v_scheduler_ocr_model
        ).strip()
        return (
            self.vos_mode
            and bool(self.v_scheduler_base_url.strip())
            and bool(model)
        )

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    @field_validator("llm_supports_vision", mode="before")
    @classmethod
    def _parse_optional_bool(cls, value: Any) -> Optional[bool]:
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned == "":
                return None
            if cleaned in ("true", "1", "yes", "on"):
                return True
            if cleaned in ("false", "0", "no", "off"):
                return False
        return value

    def get_provider_credentials(self, provider_id: str) -> tuple[str, str, str]:
        """Return ``(api_key, model, base_url)`` for a canonical provider ID or alias."""
        canonical = resolve_provider_id(provider_id)
        if canonical == "v_scheduler":
            from app.services.vos_token import get_vos_token

            return (get_vos_token(), self.v_scheduler_model or "auto", self.v_scheduler_base_url)
        preset = PRESET_BY_ID.get(canonical)
        attr_map: dict[str, tuple[str, str, str]] = {
            "openai": (self.openai_api_key, self.openai_model, self.openai_base_url),
            "anthropic": (self.anthropic_api_key, self.anthropic_model, self.anthropic_base_url),
            "google": (self.google_api_key, self.google_model, self.google_base_url),
            "qwen": (self.qwen_api_key, self.qwen_model, self.qwen_base_url),
            "deepseek": (self.deepseek_api_key, self.deepseek_model, self.deepseek_base_url),
            "zhipu": (self.zhipu_api_key, self.zhipu_model, self.zhipu_base_url),
            "kimi": (self.kimi_api_key, self.kimi_model, self.kimi_base_url),
            "doubao": (self.doubao_api_key, self.doubao_model, self.doubao_base_url),
            "siliconflow": (
                self.siliconflow_api_key,
                self.siliconflow_model,
                self.siliconflow_base_url,
            ),
            "openrouter": (
                self.openrouter_api_key,
                self.openrouter_model,
                self.openrouter_base_url,
            ),
            "openai_compatible": (
                self.openai_compatible_api_key,
                self.openai_compatible_model,
                self.openai_compatible_base_url,
            ),
        }
        api_key, model, base_url = attr_map.get(canonical, ("", "", ""))
        if preset is not None:
            if not model:
                model = preset.default_model
            if not base_url:
                base_url = preset.base_url
        return api_key, model, base_url

    def is_provider_configured(self, provider_id: str) -> bool:
        """Return True if the specified provider has required credentials configured."""
        canonical = resolve_provider_id(provider_id)
        if canonical == "v_scheduler":
            return self.vos_mode and bool(self.v_scheduler_base_url.strip())
        api_key, _model, base_url = self.get_provider_credentials(canonical)
        if not api_key.strip():
            return False
        if canonical == "openai_compatible":
            return bool(base_url.strip())
        return True

    def get_active_llm_provider(self) -> Optional[str]:
        """Get the canonical active LLM provider based on configuration."""
        if self.llm_provider:
            resolved = resolve_provider_id(self.llm_provider)
            if resolved in ("ocr_only", "none", "off", "disabled"):
                return None
            return resolved

        # On VOS, call the platform gateway with the current user's token unless
        # an operator explicitly picked another provider.
        if self.vos_mode:
            return "v_scheduler"

        # Auto-detect based on available API keys (preserve historical priority order first)
        priority_order = (
            "openai",
            "anthropic",
            "google",
            "qwen",
            "deepseek",
            "zhipu",
            *(p.id for p in PROVIDER_PRESETS if p.id not in {
                "openai", "anthropic", "google", "qwen", "deepseek", "zhipu"
            }),
        )
        for provider_id in priority_order:
            if self.is_provider_configured(provider_id):
                return provider_id

        return None

    def is_llm_configured(self) -> bool:
        """Check if any LLM provider is configured."""
        active = self.get_active_llm_provider()
        if not active:
            return False
        return self.is_provider_configured(active)


@lru_cache
def get_settings() -> Settings:
    return Settings(_env_file=get_env_file_path())


def clear_settings_cache():
    """Clear the settings cache to reload from environment."""
    get_settings.cache_clear()
