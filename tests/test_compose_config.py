"""Regression: docker-compose.yml must parse with only the bot's settings.

Deploys run `docker compose up -d --build` on the VPS. Compose validates the
whole file, including services whose profile is off. A `${VAR:?…}` required
variable for an optional service (`mcp`/`caddy`) therefore broke every deploy
on a box that hadn't configured it (2026-12-01). Optional services must use
`${VAR:-}` and validate their own config at startup instead.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    r = subprocess.run(["docker", "compose", "version"], capture_output=True)
    return r.returncode == 0


@pytest.mark.skipif(not _compose_available(), reason="docker compose CLI not installed")
def test_compose_parses_without_optional_service_settings(tmp_path):
    shutil.copy(ROOT / "docker-compose.yml", tmp_path / "docker-compose.yml")
    (tmp_path / ".env").write_text("")  # a box with no MCP/ingest settings
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MCP_", "INGEST_", "COMPOSE_"))
    }
    r = subprocess.run(
        ["docker", "compose", "config", "--quiet"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
