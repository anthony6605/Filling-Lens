"""Settings loaded from the environment (and `.env`), plus helpers for the YAML config files.

Secrets are held as `SecretStr` so they never appear in reprs or logs.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    filinglens_env: Literal["dev", "full"] = "dev"
    config_dir: Path = REPO_ROOT / "config"
    transform_dir: Path = REPO_ROOT / "transform"  # the dbt project

    # SEC
    sec_user_agent_name: str = ""
    sec_user_agent_email: str = ""
    # SEC allows 10/s; we never go above 5 (see edgar/ratelimit.py).
    sec_max_requests_per_second: float = Field(default=5.0, gt=0, le=5)
    sec_rate_limit_backend: Literal["postgres", "memory"] = "postgres"

    # Claude
    anthropic_api_key: SecretStr | None = None
    llm_monthly_budget_usd: float = Field(default=10.0, ge=0)

    # Postgres
    database_url: str = "postgresql://filinglens:filinglens@localhost:5434/filinglens"

    # Object storage. Locally RustFS with its keys; on AWS the endpoint and keys are empty and
    # boto3 uses the server's IAM role (D-053).
    s3_endpoint_url: str | None = "http://localhost:9020"
    s3_access_key: SecretStr | None = SecretStr("rustfsadmin")
    s3_secret_key: SecretStr | None = SecretStr("rustfsadmin")
    s3_bucket: str = "filinglens"
    s3_region: str = "us-east-1"

    # Lineage (D-054): Airflow's OpenLineage events are accepted only with this key.
    lineage_api_key: SecretStr | None = None
    lineage_retention_days: int = Field(default=30, ge=1)

    # Alerts
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    alert_email_from: str = ""
    alert_email_to: str = ""

    @field_validator(
        "anthropic_api_key",
        "s3_endpoint_url",
        "s3_access_key",
        "s3_secret_key",
        "lineage_api_key",
        mode="before",
    )
    @classmethod
    def _empty_key_is_none(cls, v: Any) -> Any:
        return None if v in ("", None) else v

    @property
    def sec_user_agent(self) -> str:
        """User-Agent required by the SEC: "FilingLens <name> <email>"."""
        name = self.sec_user_agent_name.strip()
        email = self.sec_user_agent_email.strip()
        if not name or not _EMAIL_RE.match(email):
            raise ValueError(
                "SEC_USER_AGENT_NAME and a valid SEC_USER_AGENT_EMAIL must be set in .env "
                "before calling sec.gov"
            )
        return f"FilingLens {name} {email}"

    @property
    def companies_file(self) -> Path:
        name = "companies.dev.yaml" if self.filinglens_env == "dev" else "companies.yaml"
        return self.config_dir / name

    def safe_dump(self) -> dict[str, Any]:
        """Settings with secrets masked, for display."""
        out = self.model_dump()
        for key, value in out.items():
            if isinstance(getattr(self, key), SecretStr) or key == "anthropic_api_key":
                out[key] = "***" if value else ""
        out["database_url"] = re.sub(r"//([^:/]+):[^@]+@", r"//\1:***@", self.database_url)
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_yaml(name: str, config_dir: Path | None = None) -> dict[str, Any]:
    path = (config_dir or get_settings().config_dir) / name
    with path.open() as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping at the top level")
    return data


def load_predecessor_ciks(settings: Settings | None = None) -> dict[str, list[str]]:
    """Ticker -> older filer CIKs (10 digits) whose filings belong to that ticker."""
    settings = settings or get_settings()
    data = load_yaml(settings.companies_file.name, settings.config_dir)
    raw = data.get("predecessor_ciks") or {}
    return {str(t).upper(): [str(c).zfill(10) for c in ciks] for t, ciks in raw.items()}


def load_tickers(settings: Settings | None = None) -> list[str]:
    settings = settings or get_settings()
    data = load_yaml(settings.companies_file.name, settings.config_dir)
    tickers = [str(t).upper().strip() for t in data.get("tickers", [])]
    if not tickers:
        raise ValueError(f"No tickers in {settings.companies_file}")
    if len(set(tickers)) != len(tickers):
        raise ValueError(f"Duplicate tickers in {settings.companies_file}")
    return tickers
