"""Application configuration and threshold loading."""

from __future__ import annotations

import json
import os
from pathlib import Path
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "thresholds.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "agencyops.db"
DEMO_DATA_DIR = PROJECT_ROOT / "data" / "demo"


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
    llm_timeout_seconds: int = Field(default=30, ge=5, le=120)
    db_path: Path = DEFAULT_DB_PATH
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    openai_model: str = "gpt-4o-mini"


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Load configuration from JSON file and environment variables.

    Args:
        config_path: Path to the JSON thresholds configuration file.

    Returns:
        Validated AppConfig instance.
    """
    raw: dict[str, object] = {}
    if config_path.exists():
        raw = json.loads(config_path.read_text(encoding="utf-8"))

    env_db = os.getenv("AGENCYOPS_DB_PATH")
    if env_db:
        raw["db_path"] = Path(env_db)

    raw["openai_api_key"] = os.getenv("OPENAI_API_KEY") or None
    raw["openai_base_url"] = os.getenv("OPENAI_BASE_URL") or None
    if os.getenv("OPENAI_MODEL"):
        raw["openai_model"] = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    return AppConfig.model_validate(raw)
