# estate-check

Lint a repo's AI-agent configuration: `CLAUDE.md` / `AGENTS.md` size budgets,
permission rules that pre-approve bypasses, agent steps in CI that allow any bot
or any shell command, unpinned MCP servers, and paths that only exist on one
laptop.

The check is one stdlib-only Python file. It only reads, never writes, and needs
nothing installed beyond `python3`, which every GitHub-hosted runner has.

## Use it in a workflow

```yaml
name: estate-check
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  estate-check:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: rarebit-one/estate-check@<sha> # v1.0.0
        with:
          mode: report   # or: enforce
```

| Input | Default | |
|---|---|---|
| `mode` | `report` | `report` annotates and never fails. `enforce` fails on any `error` finding. |
| `path` | `.` | The directory to check. It must be a git checkout, because findings are limited to tracked files. |
| `workspace` | `false` | `true` applies the tighter budgets for an org workspace root. |

The action writes each finding as an annotation on the offending line, and puts
the full table in the job summary.

Start a repo in `report` mode. Switch it to `enforce`, and make the check
required, once it comes up clean.

## Run it locally

```bash
./estate-check.py [PATH ...]              # exit 1 on any error finding
./estate-check.py --report PATH           # always exit 0
./estate-check.py --format json PATH      # machine-readable
./estate-check.py --workspace DIR         # an org workspace root (need not be a git repo)
./estate-check.py --hooks-dir DIR PATH    # also flag committed hook copies that differ from DIR
```

## Rules

| Rule | Severity | Catches |
|------|----------|---------|
| `budget.file` | warn / error | an instruction file over 120 / 200 lines (60 / 120 at a workspace root) |
| `budget.loaded` | warn / error | more than ~3k / 6k tokens of always-loaded instructions |
| `paths.mac` | error | a macOS home path (`/Users/<name>/…`) in agent config |
| `paths.dead` | warn | a backticked repo path in an instruction or skill file that doesn't exist |
| `perms.bypass` | error | an allow rule pre-approving `SKIP_*`, `--no-gpg-sign`, `--no-verify`, `sudo`, `pkexec`, `op item/read` |
| `perms.bare-bash` | error | a bare `Bash` allow rule |
| `perms.broad` | warn | an allow rule granting a whole CLI (`ssh`, `curl`, `gh api`, `python3`, …) |
| `perms.local-committed` | error | a tracked `.claude/settings.local.json` |
| `ci.allowed-bots` | error | `allowed_bots: "*"` on an agent step |
| `ci.bare-bash` | error | a bare `Bash` in an agent step's tool allowlist |
| `ci.literal-model` | warn | a literal model id in a workflow instead of a variable |
| `mcp.unpinned` | error | an MCP server run from an unpinned or `@latest` package |
| `hooks.drift` | warn | a committed hook copy that differs from `--hooks-dir` (off unless given) |
| `hooks.dangling` | error | a workspace hook symlink that resolves to nothing |
| `portability.agents-md` | info | a `CLAUDE.md` with no `AGENTS.md`, an `AGENTS.md` with no `CLAUDE.md`, or a `CLAUDE.md` that never imports `AGENTS.md` (see below) |
| `skills.model-pin` | info | a `SKILL.md` pinning a vendor model in frontmatter |
| `sync.drift` | error | a file `estate-sync` renders differs from its canonical source |
| `sync.vendored` | error | a vendored estate hook or `[[file]]` is missing, hand-edited, not executable, or absent from the lock |
| `sync.skills` | error | `.claude/skills` is not a symlink to `../.agents/skills` |
| `sync.spec` | error | `.agents/estate.lock` or `.agents/hooks.toml` is invalid |

The `sync.*` rules run only in repos that have `.agents/estate.lock` (see below),
and need Python 3.11+ for `tomllib`.

Budgets are line counts, and tokens are estimated as characters ÷ 4. Short,
router-style instruction files are followed more reliably than long ones.
Procedures belong in skills, and rules belong in hooks or CI.

## One set of instructions for every agent

Most coding agents read `AGENTS.md`. Claude Code reads `CLAUDE.md` (or
`.claude/CLAUDE.md`) instead, and pulls other files in only through `@path`
imports. A repo that keeps the two files separate ends up with two sets of rules
that drift apart, and a repo with only one of them leaves some agents with no
instructions.

`portability.agents-md` reports each of these as `info`. It never fails a run,
and it does not change how the budgets are counted.

- a `CLAUDE.md` and no `AGENTS.md`;
- an `AGENTS.md` and no `CLAUDE.md`;
- an `AGENTS.md` and a `CLAUDE.md` that never reaches it. An import counts when
  it is an `@path` outside code blocks and inline code, directly or through
  other imports. It resolves relative to the file that contains it, so
  `.claude/CLAUDE.md` needs `@../AGENTS.md`. A `CLAUDE.md` that is a symlink to
  `AGENTS.md` is the same file and passes.

To move a repo to the shared layout:

1. Put the rules every agent should follow in `AGENTS.md`: what the repo is, how
   to build and test it, and its invariants. If the repo has only a `CLAUDE.md`,
   rename it.
2. Make `CLAUDE.md` a thin entry point that imports it:

   ```md
   @AGENTS.md
   ```

3. Put anything only one vendor understands (Claude Code skills, hooks and
   permission notes, for example) below the import in `CLAUDE.md`, or in that
   vendor's own config directory, never in `AGENTS.md`. If there is nothing
   vendor-only, the one import line is the whole file.
4. Re-run `estate-check`. The finding goes away. With a bare `@AGENTS.md` line,
   `budget.loaded` now counts `AGENTS.md` too, because Claude Code loads it on
   every session.

## estate-sync: render per-vendor files

`estate-sync.py` writes a repo's per-vendor agent files from its canonical,
vendor-neutral ones. The `sync.*` rules above check that the rendered files still
match their sources, so a hand edit to a rendered file shows up in CI.

| Canonical (hand-written) | Rendered (committed) |
|---|---|
| `.agents/hooks.toml`: `[[hook]]` with `id`, optional `run` and `timeout`, and `events = [{ on, tools }]` | `.claude/settings.json`, only the `hooks` key and `env.CLAUDE_WS_ORG`; every other key is left alone |
| `.agents/estate.lock`: `org`, `targets`, the agent-estate commit, and a sha256 for each vendored hook | `.agents/hooks/<id>.sh`, estate hooks copied from agent-estate |
| `.agents/skills/` | `.claude/skills` → `../.agents/skills` |
| `.agents/estate.lock`: `[[file]]` with `path`, `source` (a repo), optional `from` (its path there), and `sha256`; `[sources]` records each source's commit | the file at `path`, copied byte-for-byte from the source (a shared workflow, a shared skill) |

Events are `session_start`, `pre_tool`, `post_tool` and `stop`. Tool classes are
`edit`, `write`, `notebook` and `bash`. A hook with `run` is repo-local; a hook
without it is an estate hook, vendored at `.agents/hooks/<id>.sh`.

```bash
./estate-sync.py --init --estate ../agent-estate PATH   # convert today's .claude/settings.json hooks
./estate-sync.py PATH                                   # re-render after editing hooks.toml or the lock
./estate-sync.py --estate ../agent-estate PATH          # also pull newer estate hooks, updating the lock
./estate-sync.py --source rarebit-one/.github=../dotgithub PATH   # refresh [[file]]s from that checkout
./estate-sync.py --check PATH                           # drift only; exit 1 on any
```

A `[[file]]` entry is how one org's canonical workflow or skill is shared with
another org's repo without cross-org `uses:` or hand-copying. Edit the file at
its source, then run `--source` in each consumer and commit. CI fails a hand
edit in a consumer as `sync.vendored`. A repo that vendors files but renders no
agent config sets `targets = []`.

The only target so far is `claude`. The loaders for Codex, opencode and qwen
are added one at a time, each once that vendor's loading has been checked. For
example, Codex ignores a project's `.codex/config.toml` and hooks until the
folder is trusted interactively, and every hook needs its own approval.

## Develop

```bash
python3 tests/estate-check.test.py
python3 tests/estate-sync.test.py
```

CI runs the tests, then runs the action against this repo in `enforce` mode. As
a negative control, it also runs the action against a deliberately bad fixture
and asserts that run fails.

## Release

Tags follow semver. Callers pin a full commit SHA with the version in a comment.

```bash
git tag -s v1.0.0 -m v1.0.0 && git push origin v1.0.0
git tag -fs v1 -m v1 v1.0.0 && git push -f origin v1   # moving major tag
```
