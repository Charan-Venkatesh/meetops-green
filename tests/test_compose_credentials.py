"""Administrator database credentials must reach only the jobs that need them (migrate, evals), never the
long-running api / mcp-server / agent containers, even when .env defines them (env_file copies .env into containers).

No Docker needed: the compose file is parsed, ${VAR:-default} is interpolated, and env_file inheritance is
simulated exactly as Compose resolves it (env_file first, then `environment` overrides)."""
import pathlib
import re

import pytest
import yaml

COMPOSE = pathlib.Path(__file__).resolve().parent.parent / "docker-compose.yml"
SECRET = "S3cretAdminPw"
ADMIN_NAMES = ("DATABASE_URL_ADMIN", "DATABASE_URL", "POSTGRES_PASSWORD")
LONG_RUNNING = ("api", "mcp-server", "agent")
JOBS = ("migrate", "evals")
DOTENV_WITH_ADMIN = {"POSTGRES_PASSWORD": SECRET, "DATABASE_URL_ADMIN": f"postgresql://postgres:{SECRET}@db:5432/meetops",
                     "DATABASE_URL": f"postgresql://postgres:{SECRET}@db:5432/meetops", "NVIDIA_API_KEY": "nvapi-x"}


def interpolate(value, env):
    if not isinstance(value, str):
        return value
    def sub(m):
        name, default = m.group(1), m.group(2)
        return env.get(name) or (default if default is not None else "")
    return re.sub(r"\$\{([A-Z_]+)(?::-([^}]*))?\}", sub, value)


def resolved(service: str, dotenv: dict) -> dict:
    """The environment a container of `service` actually receives."""
    cfg = yaml.safe_load(COMPOSE.read_text())["services"][service]
    env = {}
    if cfg.get("env_file"):                         # .env is read for env_file AND for interpolation
        env.update(dotenv)
    for k, v in (cfg.get("environment") or {}).items():
        env[k] = interpolate(str(v), dotenv)         # `environment` wins over env_file
    return env


@pytest.mark.parametrize("dotenv", [DOTENV_WITH_ADMIN, {}], ids=["admin-vars-in-.env", "empty-.env"])
@pytest.mark.parametrize("service", LONG_RUNNING)
def test_long_running_services_get_no_admin_credentials(service, dotenv):
    env = resolved(service, dotenv)
    for name in ADMIN_NAMES:
        assert not env.get(name), f"{service} receives {name}"
    flat = " ".join(f"{k}={v}" for k, v in env.items())
    assert SECRET not in flat and "postgres:postgres@" not in flat and "postgres:S3cret" not in flat
    assert "app_rw" in env["DATABASE_URL_RW"] and "app_ro" in env["DATABASE_URL_RO"]      # they still get the least-privilege roles


@pytest.mark.parametrize("job", JOBS)
def test_migration_and_evaluation_jobs_do_get_the_admin_url(job):
    env = resolved(job, DOTENV_WITH_ADMIN)
    assert env["DATABASE_URL_ADMIN"].startswith("postgresql://postgres:") and SECRET in env["DATABASE_URL_ADMIN"]


def test_admin_credentials_exist_only_for_the_database_and_the_two_jobs():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    holders = {n for n in services if any(resolved(n, DOTENV_WITH_ADMIN).get(k) for k in ADMIN_NAMES)}
    assert holders <= {"db", "migrate", "evals"}, holders
