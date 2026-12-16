"""Central configuration. Everything comes from environment variables (12-factor)."""
from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass, field


def _load_dotenv() -> None:
    """Local-dev convenience: read KEY=VALUE lines from ./.env without overriding real environment variables."""
    p = pathlib.Path(__file__).resolve().parents[2] / ".env"
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.split(" #")[0].strip().strip('"').strip("'")
            if v:
                os.environ.setdefault(k.strip(), v)


_load_dotenv()


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


@dataclass(frozen=True)
class Settings:
    # --- database: two separate roles (least privilege) ---
    database_url_rw: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL_RW", "postgresql://app_rw:app_rw_pw@localhost:5432/meetops"))
    database_url_ro: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL_RO", "postgresql://app_ro:app_ro_pw@localhost:5432/meetops"))
    database_url_admin: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL_ADMIN", "postgresql://postgres:postgres@localhost:5432/meetops"))
    rw_pool_max: int = field(default_factory=lambda: _int("RW_POOL_MAX", 10))
    ro_pool_max: int = field(default_factory=lambda: _int("RO_POOL_MAX", 3))
    ro_statement_timeout_ms: int = field(default_factory=lambda: _int("RO_STATEMENT_TIMEOUT_MS", 3000))
    ro_max_rows: int = field(default_factory=lambda: _int("RO_MAX_ROWS", 100))

    # --- services ---
    mcp_url: str = field(default_factory=lambda: os.getenv("MCP_URL", "http://localhost:8001/mcp"))
    jitsi_base_url: str = field(default_factory=lambda: os.getenv("JITSI_BASE_URL", "https://meet.jit.si"))

    # --- LLM (NVIDIA API Catalog, OpenAI-compatible) ---
    nvidia_api_key: str = field(default_factory=lambda: os.getenv("NVIDIA_API_KEY", ""))
    nvidia_base_url: str = field(default_factory=lambda: os.getenv(
        "NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"))
    nvidia_model: str = field(default_factory=lambda: os.getenv(
        "NVIDIA_MODEL", "meta/llama-3.3-70b-instruct"))
    agent_max_steps: int = field(default_factory=lambda: _int("AGENT_MAX_STEPS", 8))
    agent_deadline_s: int = field(default_factory=lambda: _int("AGENT_DEADLINE_S", 60))
    agent_history_messages: int = field(default_factory=lambda: _int("AGENT_HISTORY_MESSAGES", 20))

    # --- email ---
    smtp_host: str = field(default_factory=lambda: os.getenv("SMTP_HOST", "localhost"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 1025))
    smtp_user: str = field(default_factory=lambda: os.getenv("SMTP_USER", ""))
    smtp_pass: str = field(default_factory=lambda: os.getenv("SMTP_PASS", ""))
    smtp_starttls: bool = field(default_factory=lambda: os.getenv("SMTP_STARTTLS", "false").lower() == "true")
    sender_email: str = field(default_factory=lambda: os.getenv("SENDER_EMAIL", "noreply@meetops.local"))
    run_outbox_worker: bool = field(default_factory=lambda: os.getenv("RUN_OUTBOX_WORKER", "true").lower() == "true")


def get_settings() -> Settings:
    return Settings()
