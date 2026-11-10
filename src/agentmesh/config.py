"""Central configuration.

Everything tunable lives here so that no module has to reach for os.environ on
its own. Values come from the process environment or a .env file; see
.env.example for the full list.
"""

from __future__ import annotations

import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderName = Literal["mock", "openai", "gemini", "anthropic"]

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="AGENTMESH_",
        extra="ignore",
    )

    # --- general ---
    environment: Literal["local", "ci", "docker", "prod"] = "local"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "console"

    # --- storage ---
    data_dir: Path = REPO_ROOT / "data"
    state_dir: Path = REPO_ROOT / "var"
    app_db_file: str = "agentmesh.sqlite3"
    checkpoint_db_file: str = "checkpoints.sqlite3"

    # --- model providers ---
    model_provider: ProviderName = "mock"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-5.1"
    google_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3-pro"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-sonnet-5"
    model_timeout_seconds: float = 60.0
    model_max_retries: int = 3
    model_max_output_tokens: int = 2048
    model_temperature: float = 0.0

    # --- research agent / A2A ---
    research_agent_url: str = "http://127.0.0.1:8100/"
    research_agent_timeout_seconds: float = 90.0
    a2a_protocol_version: str = "1.0"

    # --- approval integrity ---
    # HMAC secret shared between the API process and the ticketing MCP server.
    # It is what makes an approval grant unforgeable by model output.
    approval_signing_key: SecretStr = SecretStr("dev-only-change-me")
    approval_grant_ttl_seconds: int = 24 * 3600

    # --- API ---
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_base_url: str = "http://127.0.0.1:8000"
    max_upload_bytes: int = 2 * 1024 * 1024
    allowed_upload_suffixes: tuple[str, ...] = (".txt", ".md", ".pdf")

    # --- guardrails ---
    pii_enabled: bool = True
    pii_language: str = "en"
    pii_spacy_model: str = "en_core_web_sm"
    pii_score_threshold: float = 0.45
    injection_block_threshold: float = 0.75

    # --- MCP ---
    mcp_tool_timeout_seconds: float = 30.0
    mcp_python_executable: str = Field(default_factory=lambda: sys.executable)

    @field_validator("data_dir", "state_dir")
    @classmethod
    def _absolute(cls, v: Path) -> Path:
        return v if v.is_absolute() else (REPO_ROOT / v).resolve()

    @property
    def app_db_path(self) -> Path:
        return self.state_dir / self.app_db_file

    @property
    def checkpoint_db_path(self) -> Path:
        return self.state_dir / self.checkpoint_db_file

    @property
    def policy_dir(self) -> Path:
        return self.data_dir / "policies"

    @property
    def regulatory_dir(self) -> Path:
        return self.data_dir / "regulatory"

    @property
    def graph_file(self) -> Path:
        return self.data_dir / "graph" / "regulatory_graph.json"

    def ensure_dirs(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Used by tests that patch the environment."""
    get_settings.cache_clear()
