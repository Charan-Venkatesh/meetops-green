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


def _role_url(role_env: str, user: str, pw_env: str, pw_default: str, default: str) -> str:
    """Explicit DATABASE_URL_RW/RO wins. Otherwise, on PaaS hosts that give ONE admin URL (DATABASE_URL),
    derive the least-privilege role URL: same host/db, user app_rw|app_ro, password from APP_RW|RO_PASSWORD."""
    if os.getenv(role_env):
        return os.environ[role_env]
    admin = os.getenv("DATABASE_URL_ADMIN") or os.getenv("DATABASE_URL")
    if not admin:
        return default
    from urllib.parse import quote, urlsplit, urlunsplit
    u = urlsplit(admin)
    host = u.hostname or "localhost"
    netloc = f"{user}:{quote(os.getenv(pw_env, pw_default), safe='')}@{host}" + (f":{u.port}" if u.port else "")
    return urlunsplit((u.scheme, netloc, u.path, u.query, ""))


def _int(name: str, default: int) -> int:
    """Read an integer environment variable with a default."""
    return int(os.getenv(name, default))


@dataclass(frozen=True)
class Settings:
    """All runtime configuration, read once from environment variables (immutable)."""
    # --- database: two separate roles (least privilege) ---
    database_url_rw: str = field(default_factory=lambda: _role_url(
        "DATABASE_URL_RW", "app_rw", "APP_RW_PASSWORD", "app_rw_pw", "postgresql://app_rw:app_rw_pw@localhost:5432/meetops"))
    database_url_ro: str = field(default_factory=lambda: _role_url(
        "DATABASE_URL_RO", "app_ro", "APP_RO_PASSWORD", "app_ro_pw", "postgresql://app_ro:app_ro_pw@localhost:5432/meetops"))
    database_url_admin: str = field(default_factory=lambda: os.getenv("DATABASE_URL_ADMIN") or os.getenv(
        "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/meetops"))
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
        "NVIDIA_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"))
    nvidia_stt_model: str = field(default_factory=lambda: os.getenv(
        "NVIDIA_STT_MODEL", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"))     # audio-capable model for voice input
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
    email_backend: str = field(default_factory=lambda: os.getenv("EMAIL_BACKEND", "smtp").lower())      # smtp | ses | resend
    ses_region: str = field(default_factory=lambda: os.getenv("SES_REGION", os.getenv("AWS_REGION", "ap-southeast-2")))
    # --- Gmail connector (Google OAuth). Create an OAuth client at console.cloud.google.com ---
    google_client_id: str = field(default_factory=lambda: os.getenv("GOOGLE_CLIENT_ID", ""))
    google_client_secret: str = field(default_factory=lambda: os.getenv("GOOGLE_CLIENT_SECRET", ""))
    public_base_url: str = field(default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"))
    connector_secret_key: str = field(default_factory=lambda: os.getenv("CONNECTOR_SECRET_KEY", ""))   # Fernet key
    frontend_url: str = field(default_factory=lambda: os.getenv("FRONTEND_URL", "").rstrip("/"))      # where login redirects back to (e.g. the Amplify site)
    resend_api_key: str = field(default_factory=lambda: os.getenv("RESEND_API_KEY", ""))
    resend_from: str = field(default_factory=lambda: os.getenv("RESEND_FROM", ""))                   # e.g. MeetOps <invites@your-verified-domain.com>
    run_outbox_worker: bool = field(default_factory=lambda: os.getenv("RUN_OUTBOX_WORKER", "true").lower() == "true")


def get_settings() -> Settings:
    """Return a fresh Settings snapshot of the current environment."""
    return Settings()
