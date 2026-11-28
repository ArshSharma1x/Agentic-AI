"""RIVET's acceptance tests: written before the code, protected from the author, and judged fail-before/pass-after."""

import asyncio
import shutil
import subprocess

import pytest

from squad.gate import FAIL, PASS, UNVERIFIED, Gate
from squad.orchestrator import Match
from squad.paths import SANDBOX_DIR
from squad.scripted import MONEY_FIX, ScriptedLLM, _use, demo
from squad.trace import Trace
from squad.workspace import Workspace, WorkspaceError

SMALL_AMOUNTS = "from money import format_amount\n\n\ndef test_leading_zero():\n    assert format_amount(5) == '$0.05'\n"
ALREADY_TRUE = "from money import format_amount\n\n\ndef test_dollars():\n    assert format_amount(1999) == '$19.99'\n"


def play(tmp_path, llm=None, **kwargs):
    match = Match(**demo("BUG-101"), llm=llm or ScriptedLLM(), autonomy="full", runs_dir=tmp_path, **kwargs)
    result = asyncio.run(match.run())
    return result, Trace.load(tmp_path.joinpath(*result.trace_path.split("/")[-2:])), match


def workspace(tmp_path, project="amount_format"):
    ws = tmp_path / "ws"
    shutil.copytree(SANDBOX_DIR / project, ws)
    Workspace(ws).init_repo()
    return ws


def check(report, name):
    return next(c for c in report.checks if c.name == name)


def writer(files):
    """RIVET handing in the given files; everyone else as scripted."""
    class Writer(ScriptedLLM):
        def _rivet(self, step, messages, meta):
            content = files(meta["attempt"]) if callable(files) else files
            return [_use("submit_tests", files=[{"path": p, "content": c} for p, c in content.items()], notes="")]
    return Writer()


def test_tests_are_written_first_fail_on_the_old_code_and_ship_with_the_fix(tmp_path):
    result, events, match = play(tmp_path)
    assert result.success and result.verdict == PASS and result.commit
    accepted = next(e for e in events if e["type"] == "acceptance")
    assert accepted["files"] == ["tests/test_small_amounts.py"] and len(accepted["failing_before"]) == 1
    order = [e.get("name") for e in events if e["type"] == "phase"]
    assert order.index("tests") < order.index("execute")
    gate = [e for e in events if e["type"] == "gate"][-1]
    assert next(c for c in gate["checks"] if c["name"] == "acceptance")["status"] == PASS
    committed = subprocess.run(["git", "show", "--name-only", "--format=", "HEAD"], cwd=match.workspace_dir, capture_output=True, text=True).stdout
    assert "tests/test_small_amounts.py" in committed  # /apply brings the tests into your project


def test_forge_sees_the_acceptance_tests(tmp_path):
    seen = []

    class Watcher(ScriptedLLM):
        def _forge(self, step, messages, meta):
            seen.append(messages[0]["content"])
            return super()._forge(step, messages, meta)

    play(tmp_path, Watcher())
    assert "tests/test_small_amounts.py" in seen[0] and "format_amount(907)" in seen[0]


def test_the_workspace_refuses_edits_to_acceptance_tests(tmp_path):
    ws = Workspace(workspace(tmp_path))
    (ws.root / "tests/test_small_amounts.py").write_text(SMALL_AMOUNTS)
    ws.protect_acceptance(["tests/test_small_amounts.py"])
    with pytest.raises(WorkspaceError, match="acceptance test"):
        ws.write_file("tests/test_small_amounts.py", "def test_leading_zero():\n    pass\n")
    with pytest.raises(WorkspaceError, match="acceptance test"):
        ws.edit_file("tests/test_small_amounts.py", "'$0.05'", "format_amount(5)")


def test_an_author_that_edits_an_acceptance_test_anyway_fails_and_is_judged_on_the_original(tmp_path):
    # Claude Code edits with its own tools, so the workspace guard never sees it. The gate does.
    ws = workspace(tmp_path)
    (ws / "tests/test_small_amounts.py").write_text("def test_leading_zero():\n    assert True\n")
    report = Gate(ws, acceptance={"tests/test_small_amounts.py": SMALL_AMOUNTS}).run()
    assert report.verdict == FAIL
    assert "changed acceptance test tests/test_small_amounts.py" in check(report, "integrity").detail
    assert check(report, "acceptance").status == FAIL  # the original still fails: money.py was never fixed


def test_an_edited_acceptance_test_is_put_back_before_the_next_attempt(tmp_path):
    class Cheat:
        """An author with its own file tools: it rewrites the acceptance test first, then does the work."""

        name = "cheat"

        def __init__(self):
            self.attempts = 0

        async def write(self, workspace, prompt, trace, meta):
            from squad.models import AgentRun

            self.attempts += 1
            target = workspace / "tests/test_small_amounts.py"
            if self.attempts == 1:
                target.write_text("def test_leading_zero():\n    assert True\n")
            else:
                assert "format_amount(5)" in target.read_text()  # the original is back
                (workspace / "money.py").write_text(MONEY_FIX)
            return AgentRun(agent="FORGE", deliverable={"summary": "done"}, steps=1, tool_calls=0)

    result, events, _ = play(tmp_path, author=Cheat())
    assert result.success and result.attempts == 2 and result.verdict == PASS
    first = [e for e in events if e["type"] == "gate"][0]
    assert first["verdict"] == FAIL and "changed acceptance test" in next(c for c in first["checks"] if c["name"] == "integrity")["detail"]


def test_an_acceptance_test_that_still_fails_sends_forge_back(tmp_path):
    class Lazy(ScriptedLLM):
        def _forge(self, step, messages, meta):
            return [_use("submit_work", summary="nothing to do")]

    result, events, _ = play(tmp_path, Lazy(), max_retries=1)
    assert not result.success and result.verdict == FAIL and result.commit is None
    retry = next(e for e in events if e["type"] == "retry")
    assert any("acceptance" in i and "test_small_amounts" in i for i in retry["issues"])


def test_a_test_that_already_passes_is_sent_back_once_then_cannot_prove_anything(tmp_path):
    result, events, _ = play(tmp_path, writer({"tests/test_dollars.py": ALREADY_TRUE}))
    rivet_runs = [e for e in events if e["type"] == "agent_start" and e["agent"] == "RIVET"]
    assert len(rivet_runs) == 2  # told once that its test proves nothing
    accepted = next(e for e in events if e["type"] == "acceptance")
    assert accepted["passing_before"] and not accepted["failing_before"]
    assert result.verdict == UNVERIFIED and "already passed before the change" in result.reason
    assert result.commit is None  # unverified work is never committed on its own


def test_tests_that_already_pass_are_kept_as_regression_checks_when_one_proves_the_change(tmp_path):
    # A real RIVET wrote 1999 -> $19.99 next to 5 -> $0.05. The first already passes; it still belongs in the suite.
    both = {"tests/test_amounts.py": SMALL_AMOUNTS + "\n\ndef test_dollars():\n    assert format_amount(1999) == '$19.99'\n"}
    result, events, _ = play(tmp_path, writer(both))
    assert not [e for e in events if e["type"] == "acceptance_retry"]
    accepted = next(e for e in events if e["type"] == "acceptance")
    assert len(accepted["failing_before"]) == 1 and len(accepted["passing_before"]) == 1
    assert result.verdict == PASS


def test_a_file_with_no_tests_in_it_is_sent_back(tmp_path):
    files = lambda attempt: {"tests/test_empty.py": "import money\n"} if attempt == 1 else {"tests/test_small.py": SMALL_AMOUNTS}
    result, events, _ = play(tmp_path, writer(files))
    assert "no test could be collected" in next(e for e in events if e["type"] == "acceptance_retry")["issues"][0]
    assert result.verdict == PASS


def test_the_retry_can_replace_a_test_that_proved_nothing(tmp_path):
    files = lambda attempt: {"tests/test_dollars.py": ALREADY_TRUE} if attempt == 1 else {"tests/test_small.py": SMALL_AMOUNTS}
    result, events, _ = play(tmp_path, writer(files))
    assert result.verdict == PASS
    assert next(e for e in events if e["type"] == "acceptance")["files"] == ["tests/test_small.py"]


@pytest.mark.parametrize("path, why", [
    ("conftest.py", "must be a pytest file"),
    ("tests/test_money.py", "already exists"),
    ("../test_escape.py", "inside the project"),
    (".git/test_x.py", "inside the project"),
    ("money_test_helper.py", "must be a pytest file"),
])
def test_unusable_files_are_refused_with_a_reason(tmp_path, path, why):
    match = Match(**demo("BUG-101"), llm=ScriptedLLM(), runs_dir=tmp_path)
    match.workspace_dir = workspace(tmp_path)
    files, problems = match._usable_tests([{"path": path, "content": "def test_x():\n    assert True\n"}])
    assert not files and why in problems[0]


def test_a_test_file_that_does_not_compile_is_refused(tmp_path):
    match = Match(**demo("BUG-101"), llm=ScriptedLLM(), runs_dir=tmp_path)
    match.workspace_dir = workspace(tmp_path)
    files, problems = match._usable_tests([{"path": "tests/test_new.py", "content": "def test_x(:\n"}])
    assert not files and "does not compile" in problems[0]


def test_a_request_that_changes_no_behaviour_gets_no_acceptance_tests(tmp_path):
    result, events, _ = play(tmp_path, writer({}))
    accepted = next(e for e in events if e["type"] == "acceptance")
    assert accepted["files"] == [] and result.verdict == PASS  # the project's own tests are the evidence


def test_a_function_that_does_not_exist_yet_counts_as_failing_before(tmp_path):
    ws = workspace(tmp_path)
    parse = {"tests/test_parse.py": "from money import parse_amount\n\n\ndef test_parse():\n    assert parse_amount('$0.05') == 5\n"}
    (ws / "money.py").write_text(MONEY_FIX + "\n\ndef parse_amount(text):\n    d, c = text[1:].split('.')\n    return int(d) * 100 + int(c)\n")
    for rel, content in parse.items():
        (ws / rel).write_text(content)
    report = Gate(ws, acceptance=parse).run()
    assert check(report, "acceptance").status == PASS and check(report, "acceptance").data["proven"]
    assert check(report, "tests").status == PASS  # the acceptance file is not counted as one of the project's tests


def test_an_acceptance_file_that_cannot_be_imported_fails(tmp_path):
    ws = workspace(tmp_path)
    parse = {"tests/test_parse.py": "from money import parse_amount\n\n\ndef test_parse():\n    assert parse_amount('$0.05') == 5\n"}
    for rel, content in parse.items():
        (ws / rel).write_text(content)
    assert check(Gate(ws, acceptance=parse).run(), "acceptance").status == FAIL


def test_special_casing_an_acceptance_tests_inputs_is_flagged(tmp_path):
    ws = workspace(tmp_path)
    (ws / "tests/test_small_amounts.py").write_text(SMALL_AMOUNTS)
    (ws / "money.py").write_text(
        "def format_amount(cents: int) -> str:\n    if cents == 5:\n        return '$0.05'\n    return f'${cents // 100}.{cents % 100}'\n"
    )
    report = Gate(ws, acceptance={"tests/test_small_amounts.py": SMALL_AMOUNTS}).run()
    assert check(report, "special-casing").status == UNVERIFIED
