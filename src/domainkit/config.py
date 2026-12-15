"""Application configuration, .env loading, and threshold loading."""

from __future__ import annotations

import json
import os
from pathlib import Path
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "thresholds.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "agencyops.db"
DEMO_DATA_DIR = PROJECT_ROOT / "data" / "demo"


def _load_dotenv_if_present(dotenv_path: Path = PROJECT_ROOT / ".env") -> None:
    """Populate os.environ from .env without overriding already-set variables."""
    if not dotenv_path.exists():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class AppConfig(BaseModel):
    """Typed application configuration loaded from config/thresholds.json and env."""

    currency: str = "INR"
    currency_symbol: str = "₹"
    timezone: str = "Asia/Kolkata"
    budget_consumption_warning_pct: float = Field(default=80.0, gt=0)
    delivery_margin_min_pct: float = Field(default=25.0)
    unbilled_hours_threshold: float = Field(default=25.0, ge=0)
    weekly_available_hours_per_member: float = Field(default=40.0, gt=0)
    max_analyst_tool_calls: int = Field(default=5, ge=1, le=5)
    llm_timeout_seconds: int = Field(default=45, ge=5, le=180)
    db_path: Path = DEFAULT_DB_PATH
    openrouter_api_key: str | None = None
    openrouter_model: str = "openai/gpt-4o-mini"
    phoenix_enabled: bool = True
    phoenix_collector_endpoint: str = "http://localhost:6006"
    phoenix_project_name: str = "agencyops-dev"


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Load configuration from JSON file, .env, and environment variables.

    Args:
        config_path: Path to the JSON thresholds configuration file.

    Returns:
        Validated AppConfig instance.
    """
    _load_dotenv_if_present()
    raw: dict[str, object] = {}
    if config_path.exists():
        raw = json.loads(config_path.read_text(encoding="utf-8"))

    env_db = os.getenv("AGENCYOPS_DB_PATH")
    if env_db:
        raw["db_path"] = Path(env_db)

    raw["openrouter_api_key"] = os.getenv("OPENROUTER_API_KEY") or None
    model_id = os.getenv("OPENROUTER_MODEL") or os.getenv("MODEL_NAME")
    if model_id:
        raw["openrouter_model"] = model_id

    phoenix_enabled_env = os.getenv("PHOENIX_ENABLED")
    if phoenix_enabled_env is not None:
        raw["phoenix_enabled"] = phoenix_enabled_env.strip().lower() in {"1", "true", "yes", "on"}

    if os.getenv("PHOENIX_COLLECTOR_ENDPOINT"):
        raw["phoenix_collector_endpoint"] = os.getenv("PHOENIX_COLLECTOR_ENDPOINT")
    if os.getenv("PHOENIX_PROJECT_NAME"):
        raw["phoenix_project_name"] = os.getenv("PHOENIX_PROJECT_NAME")
    if os.getenv("AGENCYOPS_LLM_TIMEOUT"):
        raw["llm_timeout_seconds"] = int(os.environ["AGENCYOPS_LLM_TIMEOUT"])
    if os.getenv("AGENCYOPS_MAX_TOOL_CALLS"):
        raw["max_analyst_tool_calls"] = int(os.environ["AGENCYOPS_MAX_TOOL_CALLS"])

    return AppConfig.model_validate(raw)
