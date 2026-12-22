"""Centralized configuration via environment variables and .env files."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv_if_present(env_path: Path = Path(".env"), override: bool = True) -> None:
    """Load variables from a local .env file.

    Strips a leading ``export `` (shell-exported files) and, by default,
    overrides stale shell variables so a locally present .env always wins.
    """
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if override or k not in os.environ:
            os.environ[k] = v


def _env_str(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _env_int(key: str, default: int) -> int:
    val = os.environ.get(key)
    return int(val) if val not in (None, "") else default


def _env_float(key: str, default: float) -> float:
    val = os.environ.get(key)
    return float(val) if val not in (None, "") else default


def _env_bool(key: str, default: bool) -> bool:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class HarnessSettings:
    harness_name: str = "verified-delivery-harness"
    harness_version: str = "2.0.0"
    harness_public_url: str = "http://localhost:8080"
    harness_host: str = "0.0.0.0"
    harness_port: int = 8080
    harness_repo_url: str = "https://github.com/org/verified-delivery-harness"

    harness_auth_secret: str = "dev-secret-change-me"
    harness_require_auth: bool = True
    harness_require_hmac: bool = True
    harness_signature_tolerance_seconds: int = 300

    harness_data_dir: Path = Path("./data")
    harness_repos_dir: Path = Path("./data/product_repos")
    harness_holdout_dir: Path = Path("./data/holdout_store")
    harness_ledger_db: Path = Path("./data/ledger.db")

    harness_prefer_gateway: bool = True
    default_llm_base_url: str = "https://api.openai.com/v1"
    default_llm_api_key: str = ""
    fallback_llm_base_url: str = ""
    fallback_llm_api_key: str = ""
    fallback_llm_model: str = ""
    model_discovery: str = "gpt-4o-mini"
    model_planner: str = "gpt-4o"
    model_builder: str = "gpt-4o"
    model_examiner: str = "claude-3-5-sonnet-20241022"
    model_runtime_extractor: str = "gpt-4o-mini"
    examiner_llm_base_url: str = ""
    examiner_llm_api_key: str = ""
    gemini_api_key: str = ""
    gemini_builder_model: str = "gemini-2.5-flash"

    github_token: str = ""
    github_org: str = ""
    github_app_id: str = ""
    github_app_installation_id: str = ""
    github_app_private_key_path: str = ""
    github_app_private_key: str = ""

    harness_test_mode_only: bool = True
    harness_max_discovery_questions: int = 60
    harness_max_repair_attempts: int = 3
    harness_max_run_budget_usd: float = 5.0
    harness_default_delivery_timeout_seconds: float = 60.0
    debug: bool = False
    dev_harness_reuse_cached_mold: bool = False
    dev_harness_cached_mold_path: Path = Path("test_files/mold.spec.json")
    dev_target_language_dev: str = ""
    dev_implement_stage: bool = False
    dev_implement_result_path: Path = Path("test_files/implement_result.json")

    @classmethod
    def from_env(cls) -> "HarnessSettings":
        _load_dotenv_if_present()
        data_dir = Path(_env_str("HARNESS_DATA_DIR", "./data"))
        secret = (
            os.environ.get("HARNESS_AUTH_SECRET")
            or os.environ.get("SIMHOURS_SIGNING_SECRET")
            or os.environ.get("SIMHOURS_REGISTRATION_SECRET")
            or "dev-secret-change-me"
        )
        require_hmac_raw = os.environ.get("HARNESS_REQUIRE_HMAC")
        if require_hmac_raw is None:
            require_hmac_raw = os.environ.get("HARNESS_VERIFY_SIGNATURES", "true")
        require_hmac = require_hmac_raw.strip().lower() in ("1", "true", "yes", "on")

        return cls(
            harness_name=_env_str("HARNESS_NAME", "verified-delivery-harness"),
            harness_version=_env_str("HARNESS_VERSION", "2.0.0"),
            harness_public_url=_env_str("HARNESS_PUBLIC_URL", "http://localhost:8080"),
            harness_host=_env_str("HARNESS_HOST", "0.0.0.0"),
            harness_port=_env_int("HARNESS_PORT", 8080),
            harness_repo_url=_env_str("HARNESS_REPO_URL", "https://github.com/org/verified-delivery-harness"),
            harness_auth_secret=secret,
            harness_require_auth=_env_bool("HARNESS_REQUIRE_AUTH", True),
            harness_require_hmac=require_hmac,
            harness_signature_tolerance_seconds=_env_int("HARNESS_SIGNATURE_TOLERANCE_SECONDS", 300),
            harness_data_dir=data_dir,
            harness_repos_dir=Path(_env_str("HARNESS_REPOS_DIR", str(data_dir / "product_repos"))),
            harness_holdout_dir=Path(_env_str("HARNESS_HOLDOUT_DIR", str(data_dir / "holdout_store"))),
            harness_ledger_db=Path(_env_str("HARNESS_LEDGER_DB", str(data_dir / "ledger.db"))),
            harness_prefer_gateway=_env_bool("HARNESS_PREFER_GATEWAY", True),
            default_llm_base_url=_env_str("DEFAULT_LLM_BASE_URL", "https://api.openai.com/v1"),
            default_llm_api_key=_env_str("DEFAULT_LLM_API_KEY", ""),
            fallback_llm_base_url=_env_str("FALLBACK_LLM_BASE_URL", ""),
            fallback_llm_api_key=_env_str("FALLBACK_LLM_API_KEY", ""),
            fallback_llm_model=_env_str("FALLBACK_LLM_MODEL", ""),
            model_discovery=_env_str("MODEL_DISCOVERY", "gpt-4o-mini"),
            model_planner=_env_str("MODEL_PLANNER", "gpt-4o"),
            model_builder=_env_str("MODEL_BUILDER", "gpt-4o"),
            model_examiner=_env_str("MODEL_EXAMINER", "claude-3-5-sonnet-20241022"),
            model_runtime_extractor=_env_str("MODEL_RUNTIME_EXTRACTOR", "gpt-4o-mini"),
            examiner_llm_base_url=_env_str("EXAMINER_LLM_BASE_URL", ""),
            examiner_llm_api_key=_env_str("EXAMINER_LLM_API_KEY", ""),
            gemini_api_key=os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "",
            gemini_builder_model=_env_str("GEMINI_BUILDER_MODEL", "gemini-2.5-flash"),
            github_token=_env_str("GITHUB_TOKEN", ""),
            github_org=_env_str("GITHUB_ORG", ""),
            github_app_id=_env_str("GITHUB_APP_ID", ""),
            github_app_installation_id=_env_str("GITHUB_APP_INSTALLATION_ID", ""),
            github_app_private_key_path=_env_str("GITHUB_APP_PRIVATE_KEY_PATH", ""),
            github_app_private_key=_env_str("GITHUB_APP_PRIVATE_KEY", ""),
            harness_test_mode_only=_env_bool("HARNESS_TEST_MODE_ONLY", True),
            harness_max_discovery_questions=_env_int("HARNESS_MAX_DISCOVERY_QUESTIONS", 60),
            harness_max_repair_attempts=_env_int("HARNESS_MAX_REPAIR_ATTEMPTS", 3),
            harness_max_run_budget_usd=_env_float("HARNESS_MAX_RUN_BUDGET_USD", 5.0),
            harness_default_delivery_timeout_seconds=_env_float("HARNESS_DEFAULT_DELIVERY_TIMEOUT_SECONDS", 60.0),
            debug=_env_bool("DEBUG", False),
            dev_harness_reuse_cached_mold=_env_bool("DEV_HARNESS_REUSE_CACHED_MOLD", False),
            dev_harness_cached_mold_path=Path(_env_str("DEV_HARNESS_CACHED_MOLD_PATH", "test_files/mold.spec.json")),
            dev_target_language_dev=_env_str("DEV_TARGET_LANGUAGE_DEV", ""),
            dev_implement_stage=_env_bool("DEV_IMPLEMENT_STAGE", False),
            dev_implement_result_path=Path(_env_str("DEV_IMPLEMENT_RESULT_PATH", "test_files/implement_result.json")),
        )

    def ensure_directories(self) -> None:
        self.harness_data_dir.mkdir(parents=True, exist_ok=True)
        self.harness_repos_dir.mkdir(parents=True, exist_ok=True)
        self.harness_holdout_dir.mkdir(parents=True, exist_ok=True)
        self.harness_ledger_db.parent.mkdir(parents=True, exist_ok=True)
