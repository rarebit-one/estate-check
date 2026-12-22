#!/usr/bin/env python3
"""Fixture tests for estate-check.py: each rule fires on a bad repo, and a clean repo passes."""
import importlib.util, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("estate_check", HERE.parent / "estate-check.py")
ec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ec)


def repo(files):
    d = Path(tempfile.mkdtemp())
    for rel, body in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "-c", "core.excludesFile=/dev/null", "-C", str(d), "add", "-A"], check=True)  # ignore personal global ignores
    return d


def rules(d, **kw):
    return {(f["rule"], f["severity"]) for f in ec.check(d, **kw)}


CLEAN = {
    "AGENTS.md": "# repo\nRun `bin/test`.\n",
    "CLAUDE.md": "@AGENTS.md\n",
    "bin/test": "#!/bin/sh\n",
    ".claude/settings.json": json.dumps({"permissions": {"allow": ["Bash(bin/test:*)", "Bash(git status:*)"]}}),
    ".github/workflows/review.yml": "jobs:\n  r:\n    steps:\n      - with:\n          allowed_bots: 'rarebit-one,claude'\n          claude_args: '--model ${{ vars.AGENT_MODEL }}'\n",
    ".mcp.json": json.dumps({"mcpServers": {"x": {"command": "npx", "args": ["-y", "@acme/mcp@1.2.3"]}}}),
}


class EstateCheck(unittest.TestCase):
    def test_clean_repo_has_no_findings(self):
        self.assertEqual(ec.check(repo(CLEAN)), [])

    def test_bypass_and_bare_bash_allows(self):
        d = repo({**CLEAN, ".claude/settings.json": json.dumps({"permissions": {"allow": [
            "Bash", "Bash(SKIP_SIGNED_COMMITS_HOOK=1 git commit:*)", "Bash(pkexec sh -c *)", "Bash(ssh:*)"]}})})
        r = rules(d)
        self.assertIn(("perms.bare-bash", "error"), r)
        self.assertIn(("perms.bypass", "error"), r)
        self.assertIn(("perms.broad", "warn"), r)

    def test_committed_local_settings(self):
        d = repo({**CLEAN, ".claude/settings.local.json": "{}"})
        self.assertIn(("perms.local-committed", "error"), rules(d))

    def test_ci_rules(self):
        wf = ("jobs:\n  a:\n    steps:\n      - with:\n          allowed_bots: '*'\n"
              "          allowed_tools: 'Bash,Read,Bash(gh pr view:*)'\n"
              "          claude_args: '--model ${{ vars.CLAUDE_MODEL || ''claude-sonnet-4-6'' }}'\n")
        r = rules(repo({**CLEAN, ".github/workflows/agent.yml": wf}))
        self.assertIn(("ci.allowed-bots", "error"), r)
        self.assertIn(("ci.bare-bash", "error"), r)
        self.assertIn(("ci.literal-model", "warn"), r)

    def test_scoped_bash_only_is_not_bare(self):
        wf = "jobs:\n  a:\n    steps:\n      - with:\n          allowed_tools: 'Read,Bash(gh pr view:*),Bash(node:*)'\n"
        self.assertNotIn(("ci.bare-bash", "error"), rules(repo({**CLEAN, ".github/workflows/agent.yml": wf})))

    def test_unpinned_mcp(self):
        d = repo({**CLEAN, ".mcp.json": json.dumps({"mcpServers": {
            "a": {"command": "npx", "args": ["-y", "@supabase/mcp-server-supabase@latest"]},
            "b": {"command": "npx", "args": ["@zilliz/claude-context-mcp"]}}})})
        self.assertEqual(sum(f["rule"] == "mcp.unpinned" for f in ec.check(d)), 2)

    def test_mac_path_and_dead_path(self):
        d = repo({**CLEAN, "AGENTS.md": "cd /Users/someone/Workspace/x\nSee `bin/missing.sh` and `bin/test`.\n"})
        r = rules(d)
        self.assertIn(("paths.mac", "error"), r)
        dead = [f for f in ec.check(d) if f["rule"] == "paths.dead"]
        self.assertEqual([f["message"].split("`")[1] for f in dead], ["bin/missing.sh"])

    def test_budgets(self):
        big = "line\n" * 250
        r = rules(repo({**CLEAN, "AGENTS.md": big}))
        self.assertIn(("budget.file", "error"), r)
        self.assertIn(("budget.file", "error"), rules(repo({**CLEAN, "AGENTS.md": "x\n" * 130}), workspace=True))
        self.assertIn(("budget.loaded", "error"), rules(repo({**CLEAN, "AGENTS.md": ("y" * 170 + "\n") * 150})))

    def test_agents_md_missing_is_info(self):
        d = repo({"CLAUDE.md": "# x\n"})
        self.assertIn(("portability.agents-md", "info"), rules(d))

    def portability(self, d):
        return [(f["file"], f["message"]) for f in ec.check(d) if f["rule"] == "portability.agents-md"]

    def test_claude_md_that_never_imports_agents_md(self):
        for body in ("# repo\nSee AGENTS.md.\n",
                     "Example:\n```md\n@AGENTS.md\n```\n",        # a fenced example is not an import
                     "~~~\n@./AGENTS.md\n~~~\n",
                     "Write `@AGENTS.md` at the top.\n",          # nor is inline code
                     "@MISSING.md\n"):
            found = self.portability(repo({**CLEAN, "CLAUDE.md": body}))
            self.assertEqual([f for f, _ in found], ["CLAUDE.md"], body)
            self.assertIn("`@AGENTS.md`", found[0][1])

    def test_claude_md_imports_agents_md(self):
        for body in ("@AGENTS.md\n", "@./AGENTS.md\n", "# repo\nShared rules: @AGENTS.md\n",
                     "```sh\nmake\n```\n@AGENTS.md\n",
                     "@docs/claude.md\n"):                         # reached through a nested import
            d = repo({**CLEAN, "CLAUDE.md": body, "docs/claude.md": "@../AGENTS.md\n"})
            self.assertEqual(self.portability(d), [], body)

    def test_import_depth_cap_takes_the_shortest_route(self):
        # shared.md is 1 hop away directly and 4 hops away via a.md; only the
        # short route stays within the 5-hop cap on the way to AGENTS.md.
        chain = {"a.md": "@b.md\n", "b.md": "@c.md\n", "c.md": "@shared.md\n",
                 "shared.md": "@next.md\n", "next.md": "@AGENTS.md\n", "AGENTS.md": "# repo\n"}
        for order in ("@shared.md\n@a.md\n", "@a.md\n@shared.md\n"):
            self.assertEqual(self.portability(repo({**chain, "CLAUDE.md": order})), [], order)
        too_deep = {**chain, "CLAUDE.md": "@a.md\n", "next.md": "@more.md\n", "more.md": "@AGENTS.md\n"}
        self.assertEqual([f for f, _ in self.portability(repo(too_deep))], ["CLAUDE.md"])

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_unreadable_import_does_not_abort(self):
        d = repo({**CLEAN, "CLAUDE.md": "@private.md\n@AGENTS.md\n", "private.md": "x\n"})
        (d / "private.md").chmod(0)
        try:
            self.assertEqual(self.portability(d), [])
        finally:
            (d / "private.md").chmod(0o644)

    def test_claude_md_symlinked_to_agents_md(self):
        d = repo({"AGENTS.md": "# repo\n"})
        (d / "CLAUDE.md").symlink_to("AGENTS.md")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        self.assertEqual(self.portability(d), [])
        r = repo({"CLAUDE.md": "# repo\n"})
        (r / "AGENTS.md").symlink_to("CLAUDE.md")
        subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
        self.assertEqual(self.portability(r), [])

    def test_agents_md_without_claude_md(self):
        found = self.portability(repo({"AGENTS.md": "# repo\n"}))
        self.assertEqual([f for f, _ in found], ["AGENTS.md"])
        self.assertIn("Claude Code does not read AGENTS.md", found[0][1])

    def test_dot_claude_claude_md_imports_relative_to_itself(self):
        base = {"AGENTS.md": "# repo\n"}
        self.assertEqual(self.portability(repo({**base, ".claude/CLAUDE.md": "@../AGENTS.md\n"})), [])
        found = self.portability(repo({**base, ".claude/CLAUDE.md": "@AGENTS.md\n"}))  # that is .claude/AGENTS.md
        self.assertEqual(found, [(".claude/CLAUDE.md", found[0][1])])
        self.assertIn("`@../AGENTS.md`", found[0][1])

    def test_portability_is_advisory_and_budget_unchanged(self):
        body = "# repo\n" + "x" * 2000 + "\n"
        d = repo({"AGENTS.md": body * 8, "CLAUDE.md": "# independent\n"})
        self.assertEqual({s for r, s in rules(d) if r == "portability.agents-md"}, {"info"})
        self.assertNotIn("budget.loaded", {r for r, _ in rules(d)})  # AGENTS.md is not loaded, so not counted
        self.assertEqual(cli(d).returncode, 0)

    def test_dir_symlink_aliases_paths(self):
        d = repo({**CLEAN, ".agents/skills/ship/SKILL.md":
                  "---\nname: ship\n---\nSee `.claude/skills/ship/SKILL.md` and `.claude/skills/gone/SKILL.md`.\n"})
        (d / ".claude/skills").symlink_to("../.agents/skills")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        dead = [f["message"].split("`")[1] for f in ec.check(d) if f["rule"] == "paths.dead"]
        self.assertEqual(dead, [".claude/skills/gone/SKILL.md"])  # the real path resolves; the missing one is still flagged
        self.assertEqual(sum(f["file"].startswith(".claude/skills/") for f in ec.check(d)), 0)  # nothing linted twice

    def test_nested_dir_symlinks(self):
        # .claude/skills -> ../.agents/skills, and inside it a per-skill link to shared/ship
        d = repo({**CLEAN, "shared/ship/SKILL.md": "x\n", ".agents/skills/local/SKILL.md": "y\n",
                  "AGENTS.md": "See `.claude/skills/ship/SKILL.md` and `.claude/skills/nope.md`.\n"})
        (d / ".agents/skills/ship").symlink_to("../../shared/ship")
        (d / ".claude").mkdir(exist_ok=True)
        (d / ".claude/skills").symlink_to("../.agents/skills")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        dead = [f["message"].split("`")[1] for f in ec.check(d) if f["rule"] == "paths.dead"]
        self.assertEqual(dead, [".claude/skills/nope.md"])

    def test_symlink_to_repo_root(self):
        d = repo({**CLEAN, "AGENTS.md": "See `mirror/bin/test` and `mirror/bin/missing`.\n"})
        (d / "mirror").symlink_to(".")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        dead = [f["message"].split("`")[1] for f in ec.check(d) if f["rule"] == "paths.dead"]
        self.assertEqual(dead, ["mirror/bin/missing"])

    def test_dir_symlink_in_non_git_workspace(self):
        d = Path(tempfile.mkdtemp())
        (d / ".agents/skills/ship").mkdir(parents=True)
        (d / ".agents/skills/ship/SKILL.md").write_text("x\n")
        (d / "AGENTS.md").write_text("See `.claude/skills/ship/SKILL.md` and `.claude/skills/nope.md`.\n")
        (d / ".claude").mkdir()
        (d / ".claude/skills").symlink_to("../.agents/skills")
        dead = [f["message"].split("`")[1] for f in ec.check(d, workspace=True) if f["rule"] == "paths.dead"]
        self.assertEqual(dead, [".claude/skills/nope.md"])

    def test_hook_drift_only_with_hooks_dir(self):
        canon = Path(tempfile.mkdtemp())
        (canon / "guard.sh").write_text("#!/bin/sh\nexit 0\n")
        d = repo({**CLEAN, ".claude/hooks/guard.sh": "#!/bin/sh\nexit 1\n"})
        self.assertNotIn(("hooks.drift", "warn"), rules(d))
        self.assertIn(("hooks.drift", "warn"), rules(d, hooks_dir=canon))
        same = repo({**CLEAN, ".claude/hooks/guard.sh": "#!/bin/sh\nexit 0\n"})
        self.assertNotIn(("hooks.drift", "warn"), rules(same, hooks_dir=canon))

    def hooked(self, target, skills_link=False):
        d = repo({**CLEAN, ".agents/skills/ship/SKILL.md": "x\n"})
        (d / ".claude/hooks").mkdir(parents=True)
        (d / ".claude/hooks/guard.sh").symlink_to(target)
        if skills_link:
            (d / ".claude/skills").symlink_to("../.agents/skills")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        return d

    def test_hooks_dangling_follows_workspace_mode_not_dir_links(self):
        # The rule is gated on workspace mode (or an explicit links=); a tracked
        # directory symlink such as .claude/skills must not switch it on or off.
        for skills_link in (False, True):
            with self.subTest(skills_link=skills_link):
                d = self.hooked("../../gone/guard.sh", skills_link)
                self.assertIn(("hooks.dangling", "error"), rules(d, workspace=True))
                self.assertNotIn(("hooks.dangling", "error"), rules(d))
                self.assertIn(("hooks.dangling", "error"), rules(d, links=True))
                self.assertNotIn(("hooks.dangling", "error"), rules(d, workspace=True, links=False))

    def test_resolving_hook_symlink_is_not_dangling(self):
        d = self.hooked("../../bin/test", skills_link=True)
        self.assertNotIn("hooks.dangling", {r for r, _ in rules(d, workspace=True)})
        self.assertNotIn("hooks.dangling", {r for r, _ in rules(d, links=True)})


def cli(d, *args, env=None):
    return subprocess.run([sys.executable, str(HERE.parent / "estate-check.py"), *args, str(d)],
                          capture_output=True, text=True, cwd=d, env=env)


class Cli(unittest.TestCase):
    def test_exit_codes(self):
        bad = repo({**CLEAN, ".claude/settings.json": json.dumps({"permissions": {"allow": ["Bash"]}})})
        self.assertEqual(cli(bad).returncode, 1)
        self.assertEqual(cli(bad, "--report").returncode, 0)
        self.assertEqual(cli(repo(CLEAN)).returncode, 0)

    def test_github_format(self):
        bad = repo({**CLEAN, "AGENTS.md": "a|b /Users/someone/x\n", "CLAUDE.md": "# no import\n",
                    ".claude/settings.json": json.dumps({"permissions": {"allow": ["Bash(ssh:*)"]}})})
        (bad / "AGENTS.md").unlink()
        subprocess.run(["git", "-C", str(bad), "rm", "-q", "--cached", "AGENTS.md"], check=True)
        (bad / "CLAUDE.md").write_text("a|b /Users/someone/x\n")
        summ = Path(tempfile.mkdtemp()) / "summary.md"
        r = cli(bad, "--format", "github", "--report", env={**os.environ, "GITHUB_STEP_SUMMARY": str(summ)})
        self.assertEqual(r.returncode, 0)
        self.assertIn("::error file=CLAUDE.md,line=1,title=paths.mac::", r.stdout)
        self.assertIn("::warning file=.claude/settings.json,title=perms.broad::", r.stdout)
        self.assertIn("::notice file=CLAUDE.md,title=portability.agents-md::", r.stdout)
        text = summ.read_text()
        self.assertIn("| error | `paths.mac` | `CLAUDE.md:1` |", text)
        self.assertIn("1 error, 1 warn, 1 info", text)

    def test_json_alias(self):
        r = cli(repo(CLEAN), "--json")
        self.assertEqual(list(json.loads(r.stdout).values()), [[]])


if __name__ == "__main__":
    unittest.main(verbosity=1)
