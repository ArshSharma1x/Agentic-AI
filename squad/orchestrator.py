"""The match: draft a squad, then run intel, plan, execute and verify with retries, then commit."""

import asyncio
import dataclasses
import os
import shutil
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from mcp import StdioServerParameters

from .agents import RADAR, ROSTER
from .blackboard import Blackboard
from .config import config_path, load_config
from .draft import Draft, Pick, draft
from .gate import FAIL, PASS, UNVERIFIED, Gate, GateReport
from .policy import POLICY_FILE, parse
from .llm import LLM
from .mcp_host import NAMESPACE_SEP, MCPHost
from .models import Ability, AgentRun, AgentSpec, MatchResult, Ticket
from .paths import RUNS_DIR
from .prompts import build_prompt
from .authors import AuthorError
from .runner import AgentError, run_agent
from .trace import Trace
from .workspace import Workspace, copy_project

AUTONOMY_LEVELS = ("manual", "semi", "full")
Approver = Callable[[str], Awaitable[bool]]


def workspace_server(path: Path) -> StdioServerParameters:
    """The squad's own server for the working copy. It cannot be replaced from the config."""
    return StdioServerParameters(command=sys.executable, args=["-m", "squad.servers.workspace"], env={**os.environ, "SQUAD_WORKSPACE": str(path)})


def your_servers() -> dict[str, tuple[StdioServerParameters, list[str] | None]]:
    """The MCP servers in squad.config.json, each with its tool allow-list (None: only its read-only tools)."""
    servers = {}
    for name, spec in load_config().mcp_servers.items():
        command = spec["command"]
        if "/" in command and not Path(command).is_absolute():
            command = str(config_path().parent / command)  # relative to the config file, not to where you ran `squad`
        params = StdioServerParameters(command=command, args=list(spec.get("args", [])), env={**os.environ, **spec.get("env", {})})
        servers[name] = (params, spec.get("tools"))
    return servers


class Match:
    """Autonomy decides when a human is asked: manual before every phase, semi before the commit, full never."""

    def __init__(
        self, ticket: Ticket, *, llm: LLM, autonomy: str = "semi", approve: Approver | None = None,
        runs_dir: Path = RUNS_DIR, max_retries: int = 2, listeners=(),
        project: Path | None = None, squad_draft: Draft | None = None,
        workspace: Path | None = None, hidden_tests: Path | None = None, author=None,
    ) -> None:
        if autonomy not in AUTONOMY_LEVELS:
            raise ValueError(f"autonomy must be one of {AUTONOMY_LEVELS}")
        if project is None and workspace is None:
            raise ValueError("a match needs a project folder to copy or an existing workspace")
        self.ticket, self.llm, self.autonomy = ticket, llm, autonomy
        self.approve, self.runs_dir, self.max_retries = approve, runs_dir, max_retries
        self.listeners = list(listeners)
        self.project, self.squad_draft = project, squad_draft  # a ready-made squad skips the default draft
        self.workspace = workspace  # a session's long-lived working copy: created on first use, reused after
        self.hidden_tests = hidden_tests  # tests the author never sees; only the gate runs them
        self.author = author  # None: the built-in FORGE loop; otherwise e.g. ClaudeCodeAuthor
        self.answer = ""
        self.verdict: str | None = None  # the gate's verdict on the last attempt, when there was one
        self.runs: list[AgentRun] = []
        self.specs: dict[str, AgentSpec] = {}  # per-match agents, e.g. RADAR with your MCP servers' tools
        self.sources: list[str] = []  # your MCP servers that connected

    async def run(self) -> MatchResult:
        started = time.monotonic()
        failure = None
        async with MCPHost() as host:
            try:
                result = await self._run(host, started)
            except Exception as err:
                # Re-raised below, after the servers shut down: errors that escape the MCP
                # client's context manager come out wrapped in an ExceptionGroup.
                failure = err
        if failure:
            raise failure
        return result

    def _new_run_dir(self, ticket_id: str) -> Path:
        run_dir = self.runs_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{ticket_id}"
        run_dir.mkdir(parents=True)
        return run_dir

    async def _run(self, host: MCPHost, started: float) -> MatchResult:
        ticket = self.ticket
        run_dir = self._new_run_dir(ticket.id)
        workspace_dir = self.workspace or run_dir / "workspace"
        if not workspace_dir.exists():
            copy_project(self.project, workspace_dir)
            Workspace(workspace_dir).init_repo()
        await host.connect("workspace", workspace_server(workspace_dir))
        # The project's policy, as it stood before any agent touched the copy.
        policy = parse(Workspace(workspace_dir).baseline_file(POLICY_FILE), f"{POLICY_FILE} in {(self.project or workspace_dir).name}")
        self.policy = policy
        self.gate = Gate(workspace_dir, hidden_tests=self.hidden_tests, policy=policy)
        self.workspace_dir = workspace_dir

        trace = Trace(run_dir / "trace.jsonl")
        trace.listeners.extend(self.listeners)
        author = f", author={self.author.name}" if self.author else ""
        trace.emit("match_start", ticket=ticket.id, title=ticket.title, autonomy=self.autonomy, llm=type(self.llm).__name__ + author)
        squad = self.squad_draft or draft(ticket)
        names = squad.names
        trace.emit(
            "draft",
            picks=[{"agent": p.agent, "reason": p.reason} for p in squad.picks],
            skipped=[{"agent": p.agent, "reason": p.reason} for p in squad.skipped],
        )
        if "RADAR" in names:
            await self._connect_sources(host, trace)

        board = Blackboard(trace)
        attempts, commit, success, reason = 0, None, False, ""
        try:
            attempts, success, reason = await self._play(ticket, names, host, board, trace)
            if "FORGE" in names and self.verdict in (PASS, UNVERIFIED) and success is not False:
                commit, reason = await self._commit(ticket, host, trace, reason)
        except (AgentError, AuthorError) as err:
            success, reason = False, str(err)

        stats = self._stats(started, attempts)
        trace.emit("match_end", success=success, verdict=self.verdict, reason=reason, attempts=attempts, commit=commit, answer=self.answer, workspace=str(workspace_dir), **stats)
        return MatchResult(
            success=success, ticket_id=ticket.id, squad=names, attempts=attempts, commit=commit,
            reason=reason, run_dir=str(run_dir), trace_path=str(trace.path), stats=stats, answer=self.answer,
            verdict=self.verdict,
        )

    async def _connect_sources(self, host, trace) -> None:
        """Your own MCP servers, for RADAR alone: it writes nothing, and its notes reach FORGE marked untrusted.
        Only tools the server marks read-only are used, unless the config lists a server's tools explicitly."""
        extra: list[str] = []
        for name, (params, allow) in your_servers().items():
            try:
                tools = await host.connect(name, params)
            except Exception as err:  # a broken server costs you that source, not the run
                trace.emit("source", server=name, ok=False, detail=" ".join(str(err).split())[:200])
                continue
            chosen = host.read_only(tools) if allow is None else [t for t in tools if t.split(NAMESPACE_SEP, 1)[1] in allow]
            trace.emit("source", server=name, ok=True, tools=chosen, withheld=len(tools) - len(chosen))
            if chosen:
                self.sources.append(name)
                extra += chosen
        if extra:
            self.specs["RADAR"] = dataclasses.replace(RADAR, abilities=RADAR.abilities + tuple(Ability("", t, t) for t in extra))

    async def _commit(self, ticket, host, trace, reason) -> tuple[str | None, str]:
        """PASS commits on the usual approval. UNVERIFIED never commits on its own: a human must accept the risk."""
        where = "in the working copy (your folder is not touched)"
        if self.verdict == UNVERIFIED:
            question = f"The gate could not verify {ticket.id} ({reason}). Commit it anyway {where}?"
            approved = bool(self.autonomy != "full" and self.approve and await self.approve(question))
            trace.emit("approval", question=question, approved=approved, autonomy=self.autonomy)
            if not approved:
                return None, f"unverified, not committed: {reason}"
        elif not await self._gate(trace, f"Commit the changes for {ticket.id} {where}?", commit=True):
            return None, "verified, but the commit was not approved (changes are left in the workspace)"
        sha = await host.call("workspace__git_commit", {"message": f"{ticket.id}: {ticket.title}"})
        trace.emit("commit", sha=sha)
        return sha, "verified and committed" if self.verdict == PASS else "unverified, committed on your approval"

    async def _play(self, ticket, squad, host, board, trace) -> tuple[int, bool, str]:
        if not await self._gate(trace, "Start the intel phase?", phase=True):
            return 0, False, "stopped before intel"
        if "RADAR" in squad:
            trace.emit("phase", name="intel")
            board.write("intel", (await self._agent("RADAR", ticket, board, host, trace, "intel", 1, [])).deliverable, "RADAR")

        if "ATLAS" in squad:
            if not await self._gate(trace, "Start the plan phase?", phase=True):
                return 0, False, "stopped before plan"
            trace.emit("phase", name="plan")
            board.write("plan", (await self._agent("ATLAS", ticket, board, host, trace, "plan", 1, [])).deliverable, "ATLAS")
        else:
            board.write("plan", {"criteria": list(ticket.acceptance_criteria), "steps": []}, "ticket")

        reviewers = [n for n in squad if n == "AEGIS"]  # model reviewers; WARDEN is the deterministic gate, not a model
        if "FORGE" not in squad:
            return await self._without_forge(ticket, squad, reviewers, host, board, trace)

        if "RIVET" in squad:
            if not await self._gate(trace, "Start the test-writing phase?", phase=True):
                return 0, False, "stopped before tests"
            trace.emit("phase", name="tests")
            await self._acceptance(ticket, board, host, trace)

        feedback: list[str] = []
        for attempt in range(1, self.max_retries + 2):
            if not await self._gate(trace, f"Start execute attempt {attempt}?", phase=True):
                return attempt - 1, False, "stopped before execute"
            trace.emit("phase", name="execute", attempt=attempt)
            board.write("work", (await self._agent("FORGE", ticket, board, host, trace, "execute", attempt, feedback)).deliverable, "FORGE")

            # The gate always runs after FORGE, whatever the squad: nothing ships on the author's word.
            trace.emit("phase", name="verify", attempt=attempt)
            report = await self._run_gate(trace)
            self._restore_acceptance()  # an author that edited them starts the next attempt from the originals
            feedback = [f"WARDEN: {i}" for i in report.issues]
            if not feedback and reviewers:
                feedback = await self._review(reviewers, ticket, board, host, trace, attempt)
            if not feedback:
                self.answer = board.snapshot()["work"].get("summary", "")
                if report.verdict == UNVERIFIED:
                    return attempt, True, "; ".join(report.unverified)
                return attempt, True, "verified"
            if attempt <= self.max_retries:
                trace.emit("retry", attempt=attempt, issues=feedback)
                # The next attempt starts a fresh conversation: tell it where the work stands.
                changed = [f"{status} {path}" for status, path in Workspace(self.workspace_dir).changes()]
                feedback = [*feedback, f"Files changed so far in the working copy: {', '.join(changed) or 'none'}"]
        return self.max_retries + 1, False, f"verification still failing after {self.max_retries + 1} attempts"

    async def _acceptance(self, ticket, board, host, trace) -> None:
        """RIVET writes tests from the request before any code exists. At least one must fail on the code as it is now,
        or none of them shows the change works; tests that already pass are kept as regression checks. One retry, then
        whatever is usable is kept."""
        feedback: list[str] = []
        files: dict[str, str] = {}
        for attempt in (1, 2):
            run = await self._agent("RIVET", ticket, board, host, trace, "tests", attempt, feedback)
            files, feedback = self._usable_tests(run.deliverable.get("files", []))
            if not files:
                if not feedback:  # nothing handed in on purpose: the request changes no behaviour
                    trace.emit("acceptance", files=[], failing_before=[], passing_before=[], notes=run.deliverable.get("notes", ""))
                    return
                if attempt == 1:
                    trace.emit("acceptance_retry", issues=feedback)
                continue
            gate = Gate(self.workspace_dir, hidden_tests=self.hidden_tests, policy=self.policy, acceptance=files)
            before = await asyncio.to_thread(gate.acceptance_before)
            ids = gate.acceptance_ids(before)
            passing = sorted(t for t in ids if before.outcomes[t] == "passed")
            if ids and len(passing) == len(ids) and attempt == 1:
                feedback = [f"every test already passes on the unchanged code, so none of them tests the change: {', '.join(passing[:8])}"]
                trace.emit("acceptance_retry", issues=feedback)
                continue
            if not ids and attempt == 1:  # nothing was collected: a broken file, not a missing feature
                feedback = [f"no test could be collected from {', '.join(files)}; check the imports and names against the code"]
                trace.emit("acceptance_retry", issues=feedback)
                continue
            break
        if not files:
            trace.emit("acceptance", files=[], failing_before=[], passing_before=[], notes="; ".join(feedback))
            return
        for rel, content in files.items():
            (self.workspace_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.workspace_dir / rel).write_text(content)
        Workspace(self.workspace_dir).protect_acceptance(list(files))
        self.gate = gate  # its baseline run, acceptance tests included, is reused by every attempt
        board.write("tests", {"files": [{"path": r, "content": c} for r, c in files.items()], "notes": run.deliverable.get("notes", "")}, "RIVET")
        trace.emit("acceptance", files=sorted(files), failing_before=sorted(set(ids) - set(passing)), passing_before=passing,
                   notes=run.deliverable.get("notes", ""))

    def _usable_tests(self, handed_in: list[dict]) -> tuple[dict[str, str], list[str]]:
        """New pytest files inside the project that compile and touch nothing that configures how tests run."""
        from .gate import is_test_config, is_test_file

        files, problems = {}, []
        for f in handed_in:
            rel, content = str(f.get("path", "")).strip().removeprefix("./"), str(f.get("content", ""))
            target = (self.workspace_dir / rel).resolve()
            if not rel or self.workspace_dir.resolve() not in target.parents or ".git" in Path(rel).parts:
                problems.append(f"{rel or '(no path)'}: must be a path inside the project")
            elif not is_test_file(rel) or is_test_config(rel):
                problems.append(f"{rel}: must be a pytest file named test_*.py (no conftest or config)")
            elif target.exists():
                problems.append(f"{rel}: already exists; acceptance tests go in new files")
            else:
                try:
                    compile(content, rel, "exec")
                except (SyntaxError, ValueError) as err:
                    problems.append(f"{rel}: does not compile ({err})")
                    continue
                files[rel] = content
        return files, problems

    def _restore_acceptance(self) -> None:
        for rel, content in self.gate.acceptance.items():
            path = self.workspace_dir / rel
            if not path.is_file() or path.read_text(errors="replace") != content:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)

    async def _run_gate(self, trace) -> GateReport:
        report = await asyncio.to_thread(self.gate.run)
        self.verdict = report.verdict
        trace.emit("gate", agent="WARDEN", **report.to_dict())
        return report

    async def _without_forge(self, ticket, squad, reviewers, host, board, trace) -> tuple[int, bool, str]:
        """Squads with no Duelist change nothing: they answer, plan or review. Findings are the result, not a defeat."""
        issues: list[str] = []
        if "WARDEN" in squad or reviewers:
            trace.emit("phase", name="verify", attempt=1)
        if "WARDEN" in squad:
            report = await self._run_gate(trace)
            tests = next((c for c in report.checks if c.name == "tests"), None)
            if tests and tests.data.get("failed"):
                issues.append(f"WARDEN: {tests.data['failed']} test(s) fail as the code stands")
            issues += [f"WARDEN: {i}" for i in report.issues + report.unverified]
        if reviewers:
            issues += await self._review(reviewers, ticket, board, host, trace, 1)
        snap = board.snapshot()
        parts: list[str] = []
        if intel := snap.get("intel"):
            parts += [intel["summary"], *[f"- {f}" for f in intel["key_facts"]]]
        if "ATLAS" in squad and (plan := snap.get("plan")):
            parts += ["Plan:", *[f"- {c}" for c in plan["criteria"]], *[f"{n}. {x}" for n, x in enumerate(plan["steps"], 1)]]
        checked = "WARDEN" in squad or reviewers
        if checked:
            parts += [f"{len(issues)} finding(s):", *[f"- {i}" for i in issues]] if issues else ["No issues found."]
        self.answer = "\n".join(parts)
        if checked:
            return 1, True, f"reviewed: {len(issues)} issue(s) found" if issues else "reviewed: clean"
        return 0, True, "planned" if "ATLAS" in squad else "answered"

    async def _review(self, reviewers, ticket, board, host, trace, attempt) -> list[str]:
        """Model reviewers can only add findings; they can never turn a failed gate into a pass."""
        runs = await asyncio.gather(*(self._agent(n, ticket, board, host, trace, "verify", attempt, []) for n in reviewers))
        feedback: list[str] = []
        for run in runs:
            passed, issues = run.deliverable["passed"], run.deliverable["issues"]
            trace.emit("verdict", agent=run.agent, passed=passed, issues=issues)
            feedback += [f"{run.agent}: {i}" for i in issues] if not passed else []
            if not passed and not issues:
                feedback.append(f"{run.agent}: rejected the work without giving a reason")
        return feedback

    async def _agent(self, name, ticket, board, host, trace, phase, attempt, feedback) -> AgentRun:
        meta = {"ticket": ticket.id, "attempt": attempt, "phase": phase}
        prompt = build_prompt(name, ticket, board.snapshot(), attempt, feedback, sources=self.sources)
        if name == "FORGE" and self.author is not None:
            prompt = prompt.replace("Implement the change, run the tests, then call submit_work.", "Implement the change.")
            run = await self.author.write(self.workspace_dir, prompt, trace, meta)
            self.runs.append(run)
            return run
        run = await run_agent(self.specs.get(name) or ROSTER[name], prompt, llm=self.llm, host=host, trace=trace, meta=meta)
        self.runs.append(run)
        return run

    async def _gate(self, trace, question, *, phase: bool = False, commit: bool = False) -> bool:
        required = (self.autonomy == "manual" and (phase or commit)) or (self.autonomy == "semi" and commit)
        if not required:
            return True
        approved = bool(self.approve and await self.approve(question))
        trace.emit("approval", question=question, approved=approved, autonomy=self.autonomy)
        return approved

    def _stats(self, started: float, attempts: int) -> dict:
        return {
            "input_tokens": sum(r.input_tokens for r in self.runs),
            "output_tokens": sum(r.output_tokens for r in self.runs),
            "tool_calls": sum(r.tool_calls for r in self.runs),
            "model_calls": sum(r.steps for r in self.runs),
            "seconds": round(time.monotonic() - started, 1),
        }
