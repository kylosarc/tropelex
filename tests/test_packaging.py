"""Packaging checks for the container image and configurable bind address."""

from pathlib import Path

from core.tropebook.web.server import _server_host, _server_port

ROOT = Path(__file__).parent.parent


class TestDockerPackaging:
    def test_dockerfile_binds_all_interfaces_and_exposes_port(self):
        content = (ROOT / "Dockerfile").read_text()

        assert "TROPELEX_HOST=0.0.0.0" in content
        assert "EXPOSE 8766" in content
        assert "HEALTHCHECK" in content
        assert "core.tropebook.web.server" in content

    def test_dockerignore_excludes_runtime_state_and_secrets(self):
        content = (ROOT / ".dockerignore").read_text()

        for entry in (".env", ".venv", "memory", "mcp_server/.venv"):
            assert entry in content

    def test_compose_mounts_memory_and_maps_port(self):
        content = (ROOT / "docker-compose.yml").read_text()

        assert '"8766:8766"' in content
        assert "./memory:/app/memory" in content
        assert "TROPELEX_HOST" in content


class TestServerBindConfig:
    def test_defaults_to_localhost(self, monkeypatch):
        monkeypatch.delenv("TROPELEX_HOST", raising=False)
        monkeypatch.delenv("TROPELEX_PORT", raising=False)

        assert _server_host() == "127.0.0.1"
        assert _server_port() == 8766

    def test_env_overrides_bind_address(self, monkeypatch):
        monkeypatch.setenv("TROPELEX_HOST", "0.0.0.0")
        monkeypatch.setenv("TROPELEX_PORT", "9000")

        assert _server_host() == "0.0.0.0"
        assert _server_port() == 9000
