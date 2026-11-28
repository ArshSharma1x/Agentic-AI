import json

import pytest

from squad.config import ConfigError, load_config


def write(tmp_path, data):
    path = tmp_path / "squad.config.json"
    path.write_text(json.dumps(data))
    return path


def test_key_comes_from_the_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert load_config(write(tmp_path, {"anthropic": {"api_key": "sk-ant-real"}})).api_key == "sk-ant-real"


def test_the_example_placeholder_counts_as_no_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert load_config(write(tmp_path, {"anthropic": {"api_key": "sk-ant-REPLACE_ME"}})).api_key is None


def test_the_environment_overrides_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    assert load_config(write(tmp_path, {"anthropic": {"api_key": "sk-ant-file"}})).api_key == "sk-ant-env"


def test_a_missing_file_is_just_no_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert load_config(tmp_path / "nope.json").api_key is None


def test_bad_json_and_bad_servers_are_reported_with_the_file_name(tmp_path):
    bad = tmp_path / "squad.config.json"
    bad.write_text("{nope")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(bad)
    with pytest.raises(ConfigError, match="mcpServers.jira"):
        load_config(write(tmp_path, {"mcpServers": {"jira": {"args": []}}}))


def test_the_committed_example_is_valid_and_has_no_usable_key(monkeypatch):
    from squad.paths import ROOT

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config = load_config(ROOT / "squad.config.example.json")
    assert config.api_key is None and config.mcp_servers == {}  # no servers of your own unless you add them


def test_relative_server_commands_resolve_against_the_config_file(tmp_path, monkeypatch):
    from squad.orchestrator import your_servers

    cfg = tmp_path / "squad.config.json"
    cfg.write_text('{"mcpServers": {"github": {"command": ".venv/bin/python", "args": ["-m", "x"]}, "docs": {"command": "python3", "tools": ["search"]}}}')
    monkeypatch.setenv("SQUAD_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path.parent)
    servers = your_servers()
    assert servers["github"][0].command == str(tmp_path / ".venv/bin/python") and servers["github"][1] is None
    assert servers["docs"][0].command == "python3" and servers["docs"][1] == ["search"]  # a bare command comes from PATH


def test_the_old_templates_bundled_servers_are_ignored(tmp_path):
    old = {n: {"command": ".venv/bin/python", "args": ["-m", f"squad.servers.{n}"]} for n in ("jira", "confluence", "workspace")}
    assert load_config(write(tmp_path, {"mcpServers": {**old, "docs": {"command": "docs-mcp"}}})).mcp_servers == {"docs": {"command": "docs-mcp"}}


def test_the_squads_own_server_cannot_be_replaced_and_tool_lists_are_checked(tmp_path):
    with pytest.raises(ConfigError, match="reserved"):
        load_config(write(tmp_path, {"mcpServers": {"workspace": {"command": "python3"}}}))
    with pytest.raises(ConfigError, match="tools must be a list"):
        load_config(write(tmp_path, {"mcpServers": {"docs": {"command": "python3", "tools": "search"}}}))
