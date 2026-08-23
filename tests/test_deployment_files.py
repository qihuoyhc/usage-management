from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_dockerfile_runs_single_non_root_worker_with_healthcheck():
    dockerfile = read("Dockerfile")

    assert "FROM python:3.12-slim" in dockerfile
    assert "USER appuser" in dockerfile
    assert "EXPOSE 9000" in dockerfile
    assert "--workers 1" in dockerfile
    assert "--interval=5m" in dockerfile
    assert "/healthz" in dockerfile
    assert "/data" in dockerfile


def test_compose_uses_persistent_volume_and_current_cliproxy_address():
    compose = read("docker-compose.yml")

    assert "host.docker.internal" in compose
    assert '"8317"' in compose or "8317" in compose
    assert "cliproxy-usage-data:/data" in compose
    assert "unless-stopped" in compose
    assert "CLIPROXY_MANAGEMENT_KEY" in compose
    assert "123456" not in compose


def test_env_example_contains_required_values_without_real_secret():
    env_example = read(".env.example")

    assert "CLIPROXY_HOST=host.docker.internal" in env_example
    assert "CLIPROXY_PORT=8317" in env_example
    assert "CLIPROXY_QUEUE=queue" in env_example
    assert "ADMIN_USERNAME=admin" in env_example
    assert "SESSION_SECRET=" in env_example
    assert "123456" not in env_example


def test_dockerignore_excludes_secrets_cache_database_and_screenshots():
    dockerignore = read(".dockerignore")

    for value in [".env", "__pycache__", "*.db", ".git", "ScreenShot_*.png"]:
        assert value in dockerignore


def test_readme_documents_startup_persistence_and_lpop_limit():
    readme = read("README.md")

    assert "docker compose up -d --build" in readme
    assert "http://localhost:9000" in readme
    assert "LPOP" in readme
    assert "不会阻止" in readme
    assert "cliproxy-usage-data" in readme

