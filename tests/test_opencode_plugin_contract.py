"""Contract checks for the project-local OpenCode V2 plugin.

These are intentionally static: the plugin runs in OpenCode's TypeScript
runtime, while the main test suite is pytest. The checks pin the API surface
that must not silently regress back to the removed V1 hooks.
"""

from pathlib import Path

PLUGIN = Path(__file__).parent.parent / ".opencode" / "plugins" / "tropelex" / "index.ts"


def test_plugin_uses_v2_define_and_context_hook():
    source = PLUGIN.read_text()

    assert "Plugin.define" in source
    assert 'ctx.session.hook("context"' in source
    assert "event.system.push" in source


def test_plugin_does_not_use_v1_hooks():
    source = PLUGIN.read_text()

    assert "beforePrompt" not in source
    assert "afterSession" not in source
    assert "onCommand" not in source


def test_plugin_preserves_server_unavailable_behavior():
    source = PLUGIN.read_text()

    assert "AbortController" in source
    assert "catch" in source
    assert "return null" in source


def test_plugin_supports_project_and_url_overrides():
    source = PLUGIN.read_text()

    assert "TROPELEX_URL" in source
    assert "TROPELEX_PROJECT" in source
    assert 'X-Tropelex-Client": "opencode"' in source


def test_plugin_captures_session_and_friction_on_idle():
    source = PLUGIN.read_text()

    assert 'types: ["session.idle"]' in source
    assert "/sessions/record" in source
    assert "/friction/scan" in source
    assert "TROPEL_EX_SECRET" in source
    assert "captured.has(sessionID)" in source


def test_global_copy_can_yield_to_project_local_copy():
    source = PLUGIN.read_text()

    assert "fileURLToPath(import.meta.url)" in source
    assert ".opencode/plugins/tropelex/index.ts" in source
    assert "existsSync" in source
