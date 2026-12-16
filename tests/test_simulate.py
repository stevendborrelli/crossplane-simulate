import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import simulate as s  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class BuildArgsTest(unittest.TestCase):
    def test_resource(self):
        args, warnings = s.build_args(s.Config(command="resource", files=["a.yaml", "dir/"], skip_plan=True, context="ctx"))
        self.assertEqual(args, ["resource", "simulate", "-f", "a.yaml,dir/", "-o", "plan", "--context", "ctx"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("skip-plan", warnings[0])

    def test_xr(self):
        cfg = s.Config(command="xr", files=["xr.yaml"], output="diff", skip_plan=True, ignore_paths=["a", "b"],
                       render_crossplane_version="v2.5.0", extra_args=["--compact"])
        args, warnings = s.build_args(cfg)
        self.assertEqual(args, ["xr", "simulate", "-f", "xr.yaml", "-o", "diff", "--skip-plan",
                                "--ignore-paths", "a,b", "--crossplane-version", "v2.5.0", "--compact"])
        self.assertEqual(warnings, [])

    def test_xr_ignores_selection(self):
        _, warnings = s.build_args(s.Config(command="xr", files=["xr.yaml"], namespace="ns", names=["a"]))
        self.assertEqual(len(warnings), 2)

    def test_composition(self):
        args, _ = s.build_args(s.Config(command="composition", files=["apis/"], namespace="team-a", names=["a", "team-b/b"]))
        self.assertEqual(args, ["composition", "simulate", "-f", "apis/", "-o", "plan",
                                "--namespace", "team-a", "--name", "a,team-b/b"])

    def test_project(self):
        args, _ = s.build_args(s.Config(command="project", project_file="p.yaml", files=["examples/x.yaml"], output="json"))
        self.assertEqual(args, ["project", "simulate", "-f", "p.yaml", "--resource-file", "examples/x.yaml", "-o", "json"])

    def test_project_without_files(self):
        args, _ = s.build_args(s.Config(command="project"))
        self.assertEqual(args, ["project", "simulate", "-f", "crossplane-project.yaml", "-o", "plan"])

    def test_errors(self):
        with self.assertRaisesRegex(s.ConfigError, "command must be"):
            s.build_args(s.Config(command="apply"))
        with self.assertRaisesRegex(s.ConfigError, "supports output plan, json, yaml"):
            s.build_args(s.Config(command="resource", files=["a"], output="diff"))
        with self.assertRaisesRegex(s.ConfigError, "needs `files`"):
            s.build_args(s.Config(command="xr"))

    def test_split_list(self):
        self.assertEqual(s.split_list("a, b\n c,,\n"), ["a", "b", "c"])


class ColorizeTest(unittest.TestCase):
    """Hand-written output covering what provider-nop can't produce, such as
    replacements and deletes."""

    def test_plan(self):
        out = s.colorize_plan(fixture("plan.txt"))
        by = {l[2:].strip(): l[0] for l in out.splitlines() if l and not l.startswith("@@")}
        self.assertEqual(by["[~] Composition.apiextensions.crossplane.io apps.demo.example.org (update)"], "!")
        self.assertEqual(by['~ region: "us-west-1" -> "us-east-1"'], "!")
        self.assertEqual(by['~ fields.engine: "mysql" -> "postgres"  # forces replacement'], "-")
        self.assertEqual(by["[+] NopResource.nop.crossplane.io team-a/checkout-cache (create)"], "+")
        self.assertEqual(by['+ fields.engine: "redis"'], "+")
        self.assertEqual(by["[-] NopResource.nop.crossplane.io team-a/checkout-queue (delete)"], "-")
        self.assertEqual(by["[=] NopResource.nop.crossplane.io team-a/checkout-bucket (no-op)"], " ")
        self.assertEqual(by["spec:"], " ")
        self.assertIn("@@ XR: App.demo.example.org team-a/checkout @@", out)
        # Indentation survives after the marker.
        self.assertIn('!           ~ region: "us-west-1" -> "us-east-1"', out)

    def test_error_lines_are_red(self):
        out = s.colorize_plan("[!] NopResource.nop.crossplane.io team-a/broken (error)\n    cannot plan: boom")
        self.assertTrue(out.startswith("- [!]"))

    def test_diff(self):
        out = s.colorize_diff(s.strip_ansi(fixture("diff.txt")))
        lines = out.splitlines()
        self.assertEqual(lines[0], "@@ NopResource/checkout-cache (added) @@")
        self.assertIn("@@ NopResource/checkout-database (modified) @@", lines)
        self.assertIn("@@ NopResource/checkout-queue (removed) @@", lines)
        self.assertIn("-       storageGB: 20", lines)
        self.assertIn("+       storageGB: 500  # forces replacement", lines)
        self.assertNotIn("---", lines)

    def test_strip_ansi(self):
        self.assertEqual(s.strip_ansi("\x1b[32m+ a\x1b[0m"), "+ a")


class JSONTest(unittest.TestCase):
    def test_plan_from_json(self):
        out = s.plan_from_json(json.loads(fixture("result.json")))
        self.assertIn("[-/+] NopResource.nop.crossplane.io team-a/checkout-database (replace)", out)
        self.assertIn('~ spec.forProvider.fields.engine: "mysql" -> "postgres"  # forces replacement', out)
        self.assertIn('~ status.atProvider.fields.id: "db-old" -> (known after apply)', out)
        self.assertIn("+ spec.forProvider.fields.password: (sensitive value)", out)
        self.assertIn("(update, approximate)", out)
        self.assertIn('- spec.forProvider.fields.description: "a"', out)
        self.assertNotIn("checkout-bucket", out)

    def test_summary(self):
        self.assertEqual(s.parse_summary("json", fixture("result.json"))["replace"], 1)
        self.assertEqual(s.parse_summary("plan", fixture("plan.txt")),
                         {"create": 1, "update": 1, "destroy": 1, "replace": 1})
        self.assertEqual(s.parse_summary("plan", "Plan: 0 to add, 2 to change, 0 to destroy, 3 require replacement.")["replace"], 3)
        self.assertIsNone(s.parse_summary("diff", fixture("diff.txt")))
        self.assertIsNone(s.parse_summary("json", "not json"))


class RenderTest(unittest.TestCase):
    def report(self, **kw):
        base = dict(command="xr", output="plan", argv=["xr", "simulate", "-f", "apps/"], exit_code=3,
                    stdout=fixture("plan.txt"), stderr="Warning: something\n", cli_version="v2.6.0-rc.1")
        base.update(kw)
        return s.Report(**base)

    def test_plan_comment(self):
        body = self.report().render(s.COMMENT_LIMIT, "<!-- m -->")
        self.assertTrue(body.startswith("<!-- m -->\n### 🟡 Crossplane xr simulate: Changes found"))
        self.assertIn("| 1 | 1 | 1 | 1 |", body)
        self.assertIn("```diff\n! [~] Composition", body)
        self.assertIn("<summary>Messages (1 line)</summary>", body)
        self.assertIn("`crossplane xr simulate -f apps/` · exit 3 · CLI v2.6.0-rc.1", body)

    def test_no_colors(self):
        body = self.report(colors=False).render(s.COMMENT_LIMIT)
        self.assertIn("```text\n[~] Composition", body)

    def test_json_comment(self):
        body = self.report(output="json", exit_code=7, stdout=fixture("result.json")).render(s.COMMENT_LIMIT)
        self.assertIn("🟠", body)
        self.assertIn("No-op", body)
        self.assertIn("**Health before apply:** 1 failing", body)
        self.assertIn("<summary>Changes</summary>", body)
        self.assertIn("- [-/+] NopResource", body)

    def test_yaml_comment(self):
        body = self.report(output="yaml", exit_code=0, stdout="plans: []\n").render(s.COMMENT_LIMIT)
        self.assertIn("✅", body)
        self.assertIn("<details><summary>Result</summary>", body)
        self.assertIn("```yaml\nplans: []", body)

    def test_error_opens_messages(self):
        body = self.report(exit_code=80, stdout="Usage: crossplane xr simulate ...\n", stderr="crossplane: error: unknown flag --nope\n").render(s.COMMENT_LIMIT)
        self.assertIn("Invalid flags", body)
        self.assertNotIn("Usage:", body)
        self.assertIn("<details open><summary>Messages", body)

    def test_truncates_to_limit(self):
        huge = "\n".join(f"  [+] NopResource.nop.crossplane.io team-a/r{i} (create)" for i in range(20000))
        body = self.report(stdout=huge, stderr="x\n" * 50000).render(s.COMMENT_LIMIT, "<!-- m -->")
        self.assertLessEqual(len(body), 65536)
        self.assertIn("more lines were cut", body)
        self.assertEqual(body.count("```"), 4)

    def test_code_block_fence(self):
        self.assertTrue(s.code_block("a ``` b", "text").startswith("````text"))

    def test_warnings(self):
        body = self.report(warnings=["`skip-plan` does nothing"]).render(s.COMMENT_LIMIT)
        self.assertIn("> [!WARNING]\n> `skip-plan` does nothing", body)


class RealOutputTest(unittest.TestCase):
    """Output from crossplane v2.6.0-rc.1 against the provider-nop demo
    (github.com/stevendborrelli/crossplane-simulate-demo)."""

    def test_xr_plan(self):
        out = s.colorize_plan(fixture("real-xr-plan.txt"))
        self.assertTrue(out.startswith("@@ XR: App.demo.example.org team-a/checkout @@"))
        self.assertIn("!   [~] App.demo.example.org team-a/checkout (update)", out)
        self.assertIn("+   [+] NopResource.nop.crossplane.io team-a/checkout-cache (create)", out)
        self.assertIn('!             ~ instanceClass: "db.small" -> "db.xlarge"', out)
        self.assertEqual(s.parse_summary("plan", fixture("real-xr-plan.txt")),
                         {"create": 1, "update": 2, "destroy": 0, "replace": 0})

    def test_approximate_resource_is_colored_by_action(self):
        out = s.colorize_plan(fixture("real-resource-plan.txt")).splitlines()
        self.assertEqual(out[0], "+ [?] NopResource.nop.crossplane.io team-a/events-topic (create)")
        self.assertIn("! [?] NopResource.nop.crossplane.io team-a/orders-queue (update)", out)
        self.assertEqual(s.colorize_plan("[?] A.b c (update, approximate)")[0], "!")

    def test_xr_diff(self):
        raw = fixture("real-xr-diff.txt")
        out = s.colorize_diff(raw)
        self.assertTrue(out.startswith("@@ App/team-a/checkout @@"))
        self.assertIn("@@ NopResource/checkout-cache (added) @@", out)
        self.assertIn("@@ NopResource/checkout-database (modified) @@", out)
        self.assertEqual(s.parse_summary("diff", raw), {"create": 1, "update": 2, "destroy": 0, "replace": 0})

    def test_xr_json(self):
        out = s.plan_from_json(json.loads(fixture("real-xr.json")))
        self.assertTrue(out.startswith("XR: App.demo.example.org team-a/checkout\n  [~] "))
        self.assertIn("  [+] NopResource.nop.crossplane.io team-a/checkout-cache (create)", out)
        self.assertNotIn("search", out)
        body = s.Report(command="xr", output="json", argv=["xr", "simulate"], exit_code=3,
                        stdout=fixture("real-xr.json"), stderr=fixture("real-xr-plan.stderr.txt")).render(s.COMMENT_LIMIT)
        self.assertIn("> [!NOTE]\n> Provider plan not run", body)
        self.assertIn("| 1 | 2 | 0 | 0 | 1 | 0 |", body)

    def test_composition_template_change_is_expanded(self):
        raw = fixture("real-composition-plan.txt")
        self.assertGreater(max(len(l) for l in raw.splitlines()), 3000)
        for out in (s.colorize_plan(raw), s.expand_plan(raw)):
            self.assertLess(max(len(l) for l in out.splitlines()), 200)
            self.assertIn("~ template: (multi-line string)", out)
            self.assertIn("@@ -38,5 +39,5 @@", out)
        colored = s.colorize_plan(raw).splitlines()
        self.assertTrue(any(l.startswith("+") and "backupRetentionDays: {{" in l for l in colored))
        self.assertTrue(any(l.startswith("-") and "lifecycleDays: 30" in l for l in colored))
        self.assertTrue(any(l.startswith("+") and "lifecycleDays: 90" in l for l in colored))

    def test_short_string_change_is_not_expanded(self):
        self.assertIsNone(s.expand_multiline('    ~ region: "us-west-1" -> "us-east-1"'))
        self.assertIsNone(s.expand_multiline("    ~ count: 1 -> 2"))

    def test_composition_diff(self):
        raw = fixture("real-composition-diff.txt")
        out = s.colorize_diff(raw)
        self.assertTrue(out.startswith("@@ Composition Changes @@"))
        self.assertIn("@@ Impact Analysis @@", out)
        self.assertIn("@@ NopResource/search-database (modified) @@", out)
        # The Composition, plus the four composed resources it changes.
        self.assertEqual(s.parse_summary("diff", raw), {"create": 0, "update": 5, "destroy": 0, "replace": 0})

    def test_messages_drop_progress(self):
        msgs = s.messages(fixture("real-xr-plan.stderr.txt"))
        self.assertNotIn("Pulling", msgs)
        self.assertNotIn("✓", msgs)
        self.assertNotIn("Simulating changes", msgs)
        self.assertIn("does not declare the DiffServer capability", msgs)


class EventTest(unittest.TestCase):
    def event(self, payload: dict) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(payload, f)
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_pr_number(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": self.event({"pull_request": {"number": 42}})}):
            os.environ.pop("INPUT_PR_NUMBER", None)
            self.assertEqual(s.pr_number(), 42)
        with mock.patch.dict(os.environ, {"INPUT_PR_NUMBER": "7"}):
            self.assertEqual(s.pr_number(), 7)

    def test_issue_comment_event(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": self.event({"issue": {"number": 9, "pull_request": {"url": "x"}}})}):
            os.environ.pop("INPUT_PR_NUMBER", None)
            self.assertEqual(s.pr_number(), 9)

    def test_push_event(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": self.event({"ref": "refs/heads/main"})}):
            os.environ.pop("INPUT_PR_NUMBER", None)
            self.assertIsNone(s.pr_number())


if __name__ == "__main__":
    unittest.main()
