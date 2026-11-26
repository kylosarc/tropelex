"""Tests for the top-level tropelex orchestration CLI."""

import json
from types import SimpleNamespace

import pytest

from core import cli


class TestStatus:
    def test_reports_running_server(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli, "_health", lambda *a, **k: {"status": "ok", "version": "1.2.0"}
        )

        assert cli.cmd_status([]) == 0
        out = capsys.readouterr().out
        assert "running" in out
        assert "1.2.0" in out

    def test_reports_stopped_server(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_health", lambda *a, **k: None)

        assert cli.cmd_status([]) == 1
        assert "not running" in capsys.readouterr().out


class TestInit:
    def test_runs_hooks_up_and_doctor_in_order(self, monkeypatch, capsys):
        calls = []
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        monkeypatch.setattr(cli, "cmd_hooks", lambda args: calls.append("hooks") or 0)
        monkeypatch.setattr(cli, "cmd_up", lambda args: calls.append("up") or 0)
        monkeypatch.setattr(cli, "cmd_doctor", lambda args: calls.append("doctor") or 0)

        assert cli.cmd_init([]) == 0
        assert calls == ["hooks", "up", "doctor"]
        assert "Next steps" in capsys.readouterr().out

    def test_skips_hooks_outside_git_repo(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""),
        )
        monkeypatch.setattr(cli, "cmd_hooks", lambda args: pytest.fail("should skip"))
        monkeypatch.setattr(cli, "cmd_up", lambda args: 0)
        monkeypatch.setattr(cli, "cmd_doctor", lambda args: 0)

        assert cli.cmd_init([]) == 0
        assert "skipped" in capsys.readouterr().out

    def test_returns_failure_if_any_step_fails(self, monkeypatch):
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        monkeypatch.setattr(cli, "cmd_hooks", lambda args: 0)
        monkeypatch.setattr(cli, "cmd_up", lambda args: 0)
        monkeypatch.setattr(cli, "cmd_doctor", lambda args: 1)

        assert cli.cmd_init([]) == 1


class TestUp:
    def test_does_not_start_when_already_running(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_health", lambda *a, **k: {"status": "ok"})
        monkeypatch.setattr(
            cli.subprocess,
            "Popen",
            lambda *a, **k: pytest.fail("should not start a second server"),
        )

        assert cli.cmd_up([]) == 0
        assert "already running" in capsys.readouterr().out

    def test_starts_server_and_waits_for_health(self, tmp_path, monkeypatch, capsys):
        health = iter([None, {"status": "ok", "version": "1.2.0"}])
        monkeypatch.setattr(cli, "_health", lambda *a, **k: next(health, {"status": "ok"}))
        monkeypatch.setattr(cli, "LOG_PATH", tmp_path / "server.log")

        class FakeProcess:
            pid = 12345

            def poll(self):
                return None

        monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: FakeProcess())

        assert cli.cmd_up([]) == 0
        out = capsys.readouterr().out
        assert "started" in out
        assert "12345" in out


class TestDoctor:
    def test_passes_when_all_checks_pass(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli,
            "_check",
            lambda label, passed, detail="": True,
        )
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(
                returncode=0, stdout=".githooks\n", stderr=""
            ),
        )

        assert cli.cmd_doctor([]) == 0
        assert "PASS" not in capsys.readouterr().out  # _check is stubbed

    def test_reports_failed_check(self, monkeypatch):
        monkeypatch.setattr(cli, "_check", lambda label, passed, detail="": False)

        assert cli.cmd_doctor([]) == 1


class TestHooks:
    def test_install_invokes_script(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: calls.append((a, k)) or SimpleNamespace(returncode=0),
        )

        assert cli.cmd_hooks(["install"]) == 0
        assert calls
        assert "install_hooks.sh" in calls[0][0][0][1]

    def test_rejects_unknown_subcommand(self, capsys):
        assert cli.cmd_hooks(["remove"]) == 2
        assert "usage" in capsys.readouterr().err


class TestService:
    def test_install_writes_unit_and_enables(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/systemctl")
        calls = []
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: calls.append(a[0])
            or SimpleNamespace(returncode=0, stdout="", stderr=""),
        )

        assert cli.cmd_service(["install"]) == 0

        unit = tmp_path / ".config" / "systemd" / "user" / "tropelex.service"
        content = unit.read_text()
        assert "ExecStart=" in content
        assert "core.tropebook.web.server" in content
        assert ["systemctl", "--user", "daemon-reload"] in calls
        assert ["systemctl", "--user", "enable", "--now", "tropelex.service"] in calls

    def test_install_without_systemctl_writes_unit_only(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)

        assert cli.cmd_service(["install"]) == 0
        assert (
            tmp_path / ".config" / "systemd" / "user" / "tropelex.service"
        ).is_file()

    def test_uninstall_removes_unit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)
        unit = tmp_path / ".config" / "systemd" / "user" / "tropelex.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("unit")

        assert cli.cmd_service(["uninstall"]) == 0
        assert not unit.exists()

    def test_rejects_unknown_subcommand(self, capsys):
        assert cli.cmd_service(["restart"]) == 2
        assert "usage" in capsys.readouterr().err


class TestOpencodeInstall:
    def test_installs_plugin_and_removes_v1(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        config_dir = tmp_path / ".config" / "opencode"
        plugins_dir = config_dir / "plugins"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "tropelex.js").write_text("// v1")
        (config_dir / "opencode.json").write_text(
            json.dumps({"plugin": ["tropelex", "other"]})
        )

        assert cli.cmd_opencode(["install"]) == 0

        assert (plugins_dir / "tropelex" / "index.ts").is_file()
        assert not (plugins_dir / "tropelex.js").exists()
        config = json.loads((config_dir / "opencode.json").read_text())
        assert config["plugin"] == ["other"]

    def test_rejects_unknown_subcommand(self, capsys):
        assert cli.cmd_opencode(["remove"]) == 2
        assert "usage" in capsys.readouterr().err


class TestDrafts:
    def test_list_prints_pending_drafts(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_resolve_project", lambda override=None: "Tropelex")
        monkeypatch.setattr(
            cli,
            "_api",
            lambda method, path, body=None: {
                "drafts": [
                    {
                        "id": "abc123",
                        "content": "Use SQLite for the queue.",
                        "confidence": "high",
                        "detected_type": "decision",
                    }
                ],
                "pending": 1,
            },
        )

        assert cli.cmd_drafts(["list"]) == 0
        out = capsys.readouterr().out
        assert "abc123" in out
        assert "Use SQLite" in out
        assert "1 pending" in out

    def test_promote_sends_explicit_category(self, monkeypatch, capsys):
        captured = {}

        def fake_api(method, path, body=None):
            captured.update(method=method, path=path, body=body)
            return {"decision": {"id": "dec123"}}

        monkeypatch.setattr(cli, "_resolve_project", lambda override=None: "Tropelex")
        monkeypatch.setattr(cli, "_api", fake_api)

        assert cli.cmd_drafts(
            ["promote", "abc123", "--category", "general"]
        ) == 0
        assert captured["method"] == "POST"
        assert captured["body"]["safety_category"] == "general"
        assert "dec123" in capsys.readouterr().out

    def test_dismiss_calls_dismiss_endpoint(self, monkeypatch):
        captured = {}

        def fake_api(method, path, body=None):
            captured.update(method=method, path=path, body=body)
            return {"draft": {"id": "abc123"}}

        monkeypatch.setattr(cli, "_resolve_project", lambda override=None: "Tropelex")
        monkeypatch.setattr(cli, "_api", fake_api)

        assert cli.cmd_drafts(["dismiss", "abc123"]) == 0
        assert captured["method"] == "POST"
        assert captured["path"].endswith("/dismiss")

    def test_api_error_returns_nonzero(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_resolve_project", lambda override=None: "Tropelex")
        monkeypatch.setattr(
            cli,
            "_api",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("401: nope")),
        )

        assert cli.cmd_drafts(["list"]) == 1
        assert "401" in capsys.readouterr().err


class TestEvents:
    def test_events_prints_rows(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli,
            "_api",
            lambda method, path: {
                "events": [
                    {
                        "timestamp": "2026-01-01T00:00:00Z",
                        "type": "decision.created",
                        "project": "Tropelex",
                        "payload": {"decision_id": "d1"},
                    }
                ]
            },
        )

        assert cli.cmd_events(["--limit", "5"]) == 0
        out = capsys.readouterr().out
        assert "decision.created" in out
        assert "Tropelex" in out
        assert "d1" in out

    def test_events_dispatch_prints_summary(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli,
            "_api",
            lambda method, path: {
                "processed": 2,
                "failed": 0,
                "dead_lettered": 0,
                "errors": [],
            },
        )

        assert cli.cmd_events(["dispatch"]) == 0
        out = capsys.readouterr().out
        assert "processed=2" in out

    def test_events_api_error_returns_nonzero(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli,
            "_api",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")),
        )

        assert cli.cmd_events([]) == 1
        assert "down" in capsys.readouterr().err


class TestTropebookDelegation:
    def test_explicit_tropebook_command(self, monkeypatch):
        captured = []
        monkeypatch.setattr(
            "core.tropebook.cli.main",
            lambda argv: captured.append(argv) or 0,
        )

        assert cli.cmd_tropebook(["search", "memory"]) == 0
        assert captured == [["search", "memory"]]

    def test_unknown_command_falls_back_to_tropebook(self, monkeypatch):
        captured = []
        monkeypatch.setattr(
            "core.tropebook.cli.main",
            lambda argv: captured.append(argv) or 0,
        )

        assert cli.main(["add", "Title", "https://example.test"]) == 0
        assert captured == [["add", "Title", "https://example.test"]]
