"""User configuration: the Anthropic key and your own MCP servers, read from squad.config.json (never committed)."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .paths import ROOT

PLACEHOLDER = "REPLACE_ME"
RESERVED_SERVERS = {"workspace"}  # the squad's own server for the working copy


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    api_key: str | None = None
    mcp_servers: dict = field(default_factory=dict)
    provider: str = "auto"  # auto, api or claude-code
    author: str = "auto"  # who writes code: auto (Claude Code if logged in), squad (built-in agent) or claude-code


def config_path() -> Path:
    return Path(os.environ.get("SQUAD_CONFIG", ROOT / "squad.config.json"))


def load_config(path: Path | None = None) -> Config:
    """The ANTHROPIC_API_KEY environment variable overrides the file. A placeholder key counts as unset."""
    path = path or config_path()
    raw: dict = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text())
        except ValueError as err:
            raise ConfigError(f"{path} is not valid JSON: {err}") from err
    key = os.environ.get("ANTHROPIC_API_KEY") or (raw.get("anthropic") or {}).get("api_key")
    if not key or PLACEHOLDER in key:
        key = None
    servers = raw.get("mcpServers") or {}
    # Older config templates copied in the bundled jira/confluence/workspace servers. Those are gone or built in.
    servers = {n: s for n, s in servers.items() if not (isinstance(s, dict) and any(str(a).startswith("squad.servers.") for a in s.get("args", [])))}
    for name, spec in servers.items():
        if not isinstance(spec, dict) or "command" not in spec:
            raise ConfigError(f"{path}: mcpServers.{name} needs a \"command\"")
        if name in RESERVED_SERVERS or "__" in name:
            raise ConfigError(f"{path}: mcpServers.{name}: that name is reserved; pick another")
        tools = spec.get("tools")
        if tools is not None and not (isinstance(tools, list) and all(isinstance(t, str) for t in tools)):
            raise ConfigError(f"{path}: mcpServers.{name}.tools must be a list of tool names")
    provider = raw.get("provider", "auto")
    if provider not in ("auto", "api", "claude-code"):
        raise ConfigError(f"{path}: provider must be auto, api or claude-code")
    author = raw.get("author", "auto")
    if author not in ("auto", "squad", "claude-code"):
        raise ConfigError(f"{path}: author must be auto, squad or claude-code")
    return Config(api_key=key, mcp_servers=servers, provider=provider, author=author)
