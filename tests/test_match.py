import asyncio
import json
import sys

import pytest

from squad.llm import LLMResponse
from squad.mcp_host import MCPHost, ToolCallError
from squad.orchestrator import Match, workspace_server
from squad.render import render
from squad.scripted import ScriptedLLM, _use, demo
from squad.trace import Trace

TRACKER = '''
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("tracker")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_issue(number: int) -> str:
    """Read an issue."""
    return f"issue {number}: amounts under a dollar lose their leading zero"


@server.tool()
def close_issue(number: int) -> str:
    """Close an issue."""
    return "closed"


server.run()
'''


def play(ticket_id, tmp_path, **kwargs):
    match = Match(**demo(ticket_id), llm=kwargs.pop("llm", ScriptedLLM()), autonomy="full", runs_dir=tmp_path, **kwargs)
    return asyncio.run(match.run())


def events_of(result, tmp_path):
    return Trace.load(tmp_path.joinpath(*result.trace_path.split("/")[-2:]))


@pytest.fixture
def tracker(tmp_path, monkeypatch):
    """A user's own MCP server in squad.config.json, with one read-only tool and one that writes."""
    server = tmp_path / "tracker.py"
    server.write_text(TRACKER)
    def configure(**spec):
        cfg = tmp_path / "squad.config.json"
        cfg.write_text(json.dumps({"mcpServers": {"tracker": {"command": sys.executable, "args": [str(server)], **spec}}}))
        monkeypatch.setenv("SQUAD_CONFIG", str(cfg))
    configure()
    return configure


def test_payments_feature_is_rejected_by_security_then_fixed(tmp_path):
    result = play("PAY-482", tmp_path)
    assert result.success and result.attempts == 2 and result.commit
    assert result.squad == ["RADAR", "ATLAS", "RIVET", "FORGE", "WARDEN", "AEGIS"]

    events = events_of(result, tmp_path)
    verdicts = [e for e in events if e["type"] == "verdict"]
    first_aegis = next(v for v in verdicts if v["agent"] == "AEGIS")
    assert not first_aegis["passed"] and "missing-authorization-check" in first_aegis["issues"][0]
    assert any(e["type"] == "retry" for e in events)
    assert events[-1]["type"] == "match_end" and events[-1]["success"]


def test_small_bug_runs_a_minimal_squad_with_no_retry(tmp_path):
    result = play("BUG-101", tmp_path)
    assert result.success and result.attempts == 1
    assert result.squad == ["RADAR", "RIVET", "FORGE", "WARDEN"]


def test_giving_up_after_max_retries_does_not_commit(tmp_path):
    result = play("PAY-482", tmp_path, max_retries=0)
    assert not result.success and result.commit is None
    assert "still failing" in result.reason


def test_semi_autonomy_asks_before_commit_and_a_no_leaves_it_uncommitted(tmp_path):
    asked = []

    async def deny(question):
        asked.append(question)
        return False

    match = Match(**demo("BUG-101"), llm=ScriptedLLM(), autonomy="semi", approve=deny, runs_dir=tmp_path)
    result = asyncio.run(match.run())
    assert len(asked) == 1 and asked[0].startswith("Commit the changes for BUG-101")
    assert result.success and result.commit is None and "not approved" in result.reason


def test_agents_cannot_use_tools_outside_their_abilities(tmp_path):
    async def attempt():
        async with MCPHost() as host:
            await host.connect("workspace", workspace_server(tmp_path))
            with pytest.raises(ToolCallError, match="not allowed"):
                await host.call_as("RADAR", {"workspace__read_file"}, "workspace__git_commit", {"message": "x"})

    asyncio.run(attempt())


def test_radar_reads_your_mcp_servers_but_only_their_read_only_tools(tmp_path, tracker):
    class Reader(ScriptedLLM):
        def _radar(self, step, messages, meta):
            if step == 0:
                assert "Connected sources (MCP servers, read-only): tracker" in messages[0]["content"]
                return [_use("tracker__get_issue", number=7), _use("tracker__close_issue", number=7)]
            return super()._radar(step, messages, meta)

    result = play("BUG-101", tmp_path, llm=Reader())
    assert result.success
    events = events_of(result, tmp_path)
    source = next(e for e in events if e["type"] == "source")
    assert source["ok"] and source["tools"] == ["tracker__get_issue"] and source["withheld"] == 1
    results = {e["tool"]: e for e in events if e["type"] == "tool_result" and e["tool"].startswith("tracker__")}
    assert results["tracker__get_issue"]["ok"] and "leading zero" in results["tracker__get_issue"]["preview"]
    assert not results["tracker__close_issue"]["ok"] and "not allowed" in results["tracker__close_issue"]["preview"]


def test_only_radar_gets_your_servers(tmp_path, tracker):
    match = Match(**demo("BUG-101"), llm=ScriptedLLM(), autonomy="full", runs_dir=tmp_path)
    assert asyncio.run(match.run()).success
    assert set(match.specs) == {"RADAR"}  # FORGE and AEGIS keep their fixed tools


def test_listing_a_servers_tools_overrides_the_read_only_rule(tmp_path, tracker):
    tracker(tools=["close_issue"])
    result = play("BUG-101", tmp_path)
    source = next(e for e in events_of(result, tmp_path) if e["type"] == "source")
    assert source["tools"] == ["tracker__close_issue"] and source["withheld"] == 1


def test_a_server_that_will_not_start_costs_that_source_not_the_run(tmp_path, monkeypatch):
    cfg = tmp_path / "squad.config.json"
    cfg.write_text(json.dumps({"mcpServers": {"broken": {"command": str(tmp_path / "no-such-server")}}}))
    monkeypatch.setenv("SQUAD_CONFIG", str(cfg))
    result = play("BUG-101", tmp_path)
    assert result.success and result.verdict == "PASS"
    source = next(e for e in events_of(result, tmp_path) if e["type"] == "source")
    assert not source["ok"] and render(source)


def test_agent_that_never_hands_in_work_is_stopped(tmp_path):
    class Chatty:
        async def complete(self, **_):
            return LLMResponse([{"type": "text", "text": "thinking..."}])

    result = play("BUG-101", tmp_path, llm=Chatty())
    assert not result.success and result.commit is None
    assert "stopped without calling" in result.reason


def test_every_event_renders_or_is_deliberately_skipped(tmp_path):
    result = play("BUG-101", tmp_path)
    events = events_of(result, tmp_path)
    skipped = {e["type"] for e in events if render(e) is None}
    assert skipped <= {"agent_start", "blackboard"}
