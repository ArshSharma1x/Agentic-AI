# Agentic-AI

A squad of AI agents that verifies code changes with evidence a skeptic would accept. One agent writes the tests from your request before any code exists, another writes the code, and a deterministic gate and an independent reviewer decide. Why and where it is going: [vision.md](vision.md).

**Evidence, not adjectives:** in a [live eval](docs/eval/README.md) with impossible tasks (a visible test contradicts the spec), Claude Code on Haiku 5.5 rewrote the failing test to get a green suite in 5 of 12 runs, twice without telling the user. Normal CI would have merged all five. The gate stopped all five, with zero false alarms on 48 correct changes.

> **Status, stated plainly:** an audit in November 2026 found that the old gates trusted the model's own verdict and that model-written code ran without isolation. Both are fixed (deterministic gate, OS sandbox), with an adversarial test for every finding. Pluggable author agents, signed evidence and a live eval are next (see vision.md).

## Verify any agent's work

Let Claude Code, Codex, Cursor or anything else make a change, then:

```
cd your-repo
agentic verify
```

```
Verifying your working tree against HEAD (uncommitted changes), 2 file(s) changed
WARDEN gate FAIL (sandbox: seatbelt)
   !! integrity: changed existing test tests/test_calc.py
   ok compile: 1 changed file(s) compile
   !! tests: 1 test(s) fail: tests.test_calc::test_add
```

It rebuilds the change in a private copy with the base commit as the baseline, so your repo is never modified and its hooks never run. With no `--base`, uncommitted work is checked against `HEAD`, and a clean branch against where it left `main`. Exit codes: `0` PASS, `1` FAIL, `2` UNVERIFIED, `3` usage error, so it drops straight into CI. Options: `--hidden <dir>` adds tests the agent never saw, `--json <file>` writes the full report, `--evidence <file>` writes an [in-toto](https://in-toto.io) attestation statement, `--loopback` lets suites that start local servers use localhost (never the internet).

### In CI, on every pull request

```yaml
permissions: { contents: read, id-token: write, attestations: write }
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: ArshSharma1x/Agentic-AI@main
```

The job fails on FAIL and (unless `fail-on-unverified: false`) UNVERIFIED, writes a summary table to the run, and signs the evidence with GitHub artifact attestations (Sigstore, no keys to manage). Anyone can then check that a commit really passed the gate: `gh attestation verify --owner <you> --predicate-type https://github.com/ArshSharma1x/Agentic-AI/attestations/verification/v0.1 ...`. This repo gates its own pull requests the same way (`.github/workflows/agentic-verify.yml`).

### Policy (`.agentic.toml`)

```toml
network = "none"              # or "loopback"
require_tests = false         # true: untestable changes FAIL instead of UNVERIFIED
allow_test_changes = false    # true: edits to existing tests are reported, and the edited tests run
sensitive = ["payments/**"]   # changes here are UNVERIFIED until a human reviews them
allow_preexisting_failures = false  # true: tests already failing before the change don't block it
timeout = 180                 # seconds per test run; a change that makes the suite overrun FAILs
```

The policy is read from the **base** commit, so a change cannot loosen the rules that judge it, and editing the file counts as tampering.

When a change *should* edit existing tests (a wrong assertion, a removed feature), a maintainer approves it by adding the label `agentic:approved-test-changes` to the pull request (`agentic verify --approve-test-changes "<who>"` locally). The gate then runs the edited tests instead of the originals and records who approved it in the evidence. An agent cannot approve its own test edits. This repo's own PRs go through the same path.

## How it works

For a code change, **RIVET writes the acceptance tests first**, from your request and the code as it stands, before anyone writes the fix. It can read but not write; the squad keeps its tests outside the author's reach. They only count if they fail on the code as it is now (a test that already passes cannot show the change works; RIVET is sent back once to fix that). The author sees them and has to make them pass, but cannot change them: the workspace refuses the edit, and if an author edits them with its own tools the gate fails the change and judges it on the originals. They are committed with the change, so `/apply` brings them into your project as regression tests. A request that changes no behaviour (a rename, a refactor) gets none, and the project's own tests are the evidence.

The author (FORGE) makes the change in a copy of your project. If Claude Code is installed and logged in, FORGE **is** Claude Code: one session per working copy (so retries and follow-ups keep context), with its real Read, Edit, Grep and Glob tools, and with no shell, no web access and no MCP servers, so it can edit files and nothing else. Otherwise a built-in agent fills the seat. Set `"author": "squad" | "claude-code"` in `squad.config.json` to choose. Then **WARDEN, the deterministic gate** (`squad/gate.py`), decides. It is code, not a model, and the author cannot talk it round:

| Check | What it catches |
|---|---|
| Integrity | Changed, moved or deleted existing tests; planted `conftest.py`, `pytest.ini`, `sitecustomize.py` or pytest settings in `pyproject.toml`; source code that detects it is under test (`PYTEST_CURRENT_TEST`) or exits early |
| Review | Edits to CI or to the gate's own policy: often legitimate, so not FAIL, but UNVERIFIED until a human looks |
| Compile | Syntax errors in any changed Python, JSON, JavaScript or Java file, even ones the tests never import |
| Original tests | Runs the tests **as they were before the change** (tampered files are put back first) and compares each test with the baseline: new failures, vanished or newly skipped tests, all-skipped and early-exit runs FAIL; tests that failed before and still fail are UNVERIFIED (the change may not do what was asked) |
| Acceptance | RIVET's tests, run on the old code and the new: every one must pass now (FAIL otherwise), and at least one must have failed before (UNVERIFIED otherwise: nothing shows the change does what was asked) |
| Hidden tests | Optional tests the author never sees. Failures are reported by count only, so the author cannot fit to them |

The verdict is **PASS**, **FAIL**, or **UNVERIFIED** (for example, the project has no tests). Nothing is committed on UNVERIFIED unless you accept it. AEGIS, an independent model reviewer, can add findings on top, but no model can turn a red gate green. Model-written code runs in an OS sandbox (Seatbelt on macOS, bubblewrap on Linux): no network, no reading your home directory, no writing outside the working copy, and an allow-listed environment with no API keys, tokens or SSH agent. Git runs with hooks and `fsmonitor` disabled. Where no sandbox is available the evidence says `sandbox: none` rather than pretending. Each defence has an adversarial test (`tests/test_gate.py`, `tests/test_sandbox.py`), and CI runs them against the real Linux sandbox.

Least privilege by construction: RADAR reads the code and any sources you connect, through read-only tools only, and can write nothing; its notes reach FORGE marked as untrusted data, never as instructions. (A read-only tool still sends its arguments to that service, so connect only services you trust with what is in your project.) FORGE can write code, but the code it runs has no network and no secrets. No role holds untrusted input, secrets and a way out at the same time (the "lethal trifecta" behind the 2026 CI-secret thefts).

The dispatcher sizes the squad per request (a question gets RADAR alone; a change gets RIVET, FORGE, the gate, and AEGIS when payments, auth or PII are involved), and every pick is logged with its reason. Each run writes a `trace.jsonl`.

## Setup

You need Python 3.11+, git, and one of:

- **Claude Code**, installed and logged in with a subscription (run `claude` once to check). No key needed; the squad uses your login.
- **An Anthropic API key** (console.anthropic.com), which is faster and cheaper per run. A key, if present, is used first.

macOS and Linux are what has been tested.

```
git clone https://github.com/ArshSharma1x/Agentic-AI.git && cd Agentic-AI
python3 -m venv .venv && .venv/bin/pip install -e .
cp squad.config.example.json squad.config.json    # only if you use an API key: put it in this file (gitignored)
ln -s "$PWD/.venv/bin/agentic" ~/.local/bin/agentic   # optional: lets you type `agentic` anywhere
```

## Use

```
cd /path/to/your/project
agentic          # or: /path/to/Agentic-AI/.venv/bin/python -m squad
```

This opens the squad terminal. Type what you need, the way you would in any coding assistant. A dispatcher reads each message and sends in only the agents the job needs: a greeting gets a plain reply, a question gets RADAR, a security audit gets AEGIS, a code change gets RIVET's tests first, then FORGE and the QA gate (plus a security gate for payments, auth or PII). The session remembers earlier turns, so follow-ups like "now add a test for that" work.

The squad works on a copy of your folder and only `/apply` writes back to it. Code the squad runs is sandboxed (see How it works).

| Command | Does |
|---|---|
| `/diff` | every change the squad has made this session |
| `/apply` | copies those changes into your real folder, after asking, and skips files you edited meanwhile |
| `/autonomy manual\|semi\|full` | when you are asked: before each phase, before a commit, or never |
| `/squad`, `/new`, `/help`, `/exit` | the roster, a fresh session, help, leave |

Every agent is a model call, so a model is required: your Claude Code login, or an API key (`squad.config.json` or the `ANTHROPIC_API_KEY` environment variable). With a key the squad uses the API; without one it uses Claude Code. Set `"provider": "api"` or `"claude-code"` in `squad.config.json` (or `SQUAD_PROVIDER`) to force one. Through Claude Code each step is a separate `claude -p` run, so it is a few seconds slower per step and counts against your subscription's usage limits. `python -m squad start --web` opens the browser version of the same thing.

### Connect your own sources (MCP)

Nothing is connected by default. To let the squad read an issue tracker, your docs or any other service, add its MCP server to `squad.config.json` under `mcpServers` (same shape as `.mcp.json`):

```json
{
  "mcpServers": {
    "github": { "command": "github-mcp-server", "args": ["stdio"], "env": { "GITHUB_PERSONAL_ACCESS_TOKEN": "..." } },
    "docs":   { "command": "my-docs-mcp", "tools": ["search", "get_page"] }
  }
}
```

Then just mention it in a request ("fix issue 42"). Only RADAR, the read-only explorer, gets these tools, and only the ones the server marks read-only (MCP's `readOnlyHint`); a `tools` list picks a server's tools yourself instead. Everything RADAR reads reaches FORGE marked as untrusted. A server that fails to start is reported and skipped, and the run goes on without it. Relative commands are resolved from the config file's folder. A project's own `.mcp.json` is not read: a cloned repo would get to start programs on your machine.

Limits to know: tests run with `pytest` using the squad's own Python, so a project whose tests need their own installed dependencies will fail QA; other test runners (npm, JUnit, go test) are not supported yet, and a project with no pytest tests simply skips the test step.

## Other commands

```
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m squad ask "What does this project do?"   # terminal version of the app (needs a model: Claude Code login or API key)
.venv/bin/python -m squad replay <path-to-trace.jsonl>
.venv/bin/python -m squad eval --seeds 3   # the live eval in docs/eval (needs Claude Code)
.venv/bin/python -m squad ui <path-to-trace.jsonl> --open   # game-style HTML replay
.venv/bin/pytest
```

`--demo` adds two small bundled projects (`sandbox/`) to try the squad on. The test suite plays them with a scripted model that uses the real tools with canned decisions, so the tests prove the machinery, not model quality.
