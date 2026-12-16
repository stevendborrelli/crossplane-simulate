#!/usr/bin/env python3
"""Runs `crossplane <command> simulate`, reports the result, and gates on it.

Uses only the standard library, so it runs on any runner with python3.
Configuration comes from INPUT_* environment variables set by action.yml.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field

COMMANDS = ("resource", "xr", "composition", "project")
OUTPUTS = {
    "resource": ("plan", "json", "yaml"),
    "xr": ("plan", "diff", "json", "yaml"),
    "composition": ("plan", "diff", "json", "yaml"),
    "project": ("plan", "diff", "json", "yaml"),
}
# Commands that render composites, and so take the render and diff flags.
RENDERING = ("xr", "composition", "project")
# Commands that select composites already in the cluster.
SELECTING = ("composition", "project")

# Exit codes documented by `crossplane <command> simulate --help`.
STATUSES = {
    0: ("no-changes", "✅", "No changes"),
    1: ("error", "❌", "Simulation failed"),
    2: ("validation-error", "❌", "Schema validation failed"),
    3: ("changes", "🟡", "Changes found"),
    4: ("failing", "🟠", "No changes, but resources are failing"),
    7: ("changes-and-failing", "🟠", "Changes found, and resources are failing"),
    80: ("invalid-flags", "❌", "Invalid flags; nothing was simulated"),
    130: ("interrupted", "⛔", "Simulation was interrupted"),
}
ERROR_CODES = {1, 2, 80, 130}

# GitHub rejects comments over 65536 characters, and job summaries over 1 MiB.
COMMENT_LIMIT = 60_000
SUMMARY_LIMIT = 900_000

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class ConfigError(Exception):
    """An input is invalid."""


# --------------------------------------------------------------------------
# Inputs and arguments


def env(name: str, default: str = "") -> str:
    return os.environ.get(f"INPUT_{name}", default).strip()


def truthy(value: str) -> bool:
    return value.strip().lower() in ("true", "yes", "1", "on")


def split_list(value: str) -> list[str]:
    """Splits a comma- or newline-separated input, dropping blanks."""
    return [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]


@dataclass
class Config:
    command: str
    output: str = "plan"
    files: list[str] = field(default_factory=list)
    project_file: str = "crossplane-project.yaml"
    context: str = ""
    namespace: str = ""
    names: list[str] = field(default_factory=list)
    skip_plan: bool = False
    providers: str = ""
    image_configs: str = ""
    ignore_paths: list[str] = field(default_factory=list)
    function_credentials: str = ""
    render_crossplane_version: str = ""
    timeout: str = ""
    extra_args: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            command=env("COMMAND").lower(),
            output=(env("OUTPUT") or "plan").lower(),
            files=split_list(env("FILES")),
            project_file=env("PROJECT_FILE") or "crossplane-project.yaml",
            context=env("CONTEXT"),
            namespace=env("NAMESPACE"),
            names=split_list(env("NAMES")),
            skip_plan=truthy(env("SKIP_PLAN")),
            providers=env("PROVIDERS"),
            image_configs=env("IMAGE_CONFIGS"),
            ignore_paths=split_list(env("IGNORE_PATHS")),
            function_credentials=env("FUNCTION_CREDENTIALS"),
            render_crossplane_version=env("RENDER_CROSSPLANE_VERSION"),
            timeout=env("TIMEOUT"),
            extra_args=shlex.split(env("ARGS")),
        )


def build_args(cfg: Config) -> tuple[list[str], list[str]]:
    """Returns the simulate arguments and warnings about ignored inputs."""
    if cfg.command not in COMMANDS:
        raise ConfigError(f"command must be one of {', '.join(COMMANDS)}, not {cfg.command!r}")
    if cfg.output not in OUTPUTS[cfg.command]:
        raise ConfigError(
            f"{cfg.command} simulate supports output {', '.join(OUTPUTS[cfg.command])}, not {cfg.output!r}"
        )

    warnings: list[str] = []
    args = [cfg.command, "simulate"]

    if cfg.command == "project":
        args += ["-f", cfg.project_file]
        if cfg.files:
            args += ["--resource-file", ",".join(cfg.files)]
    else:
        if not cfg.files:
            raise ConfigError(f"{cfg.command} simulate needs `files`")
        args += ["-f", ",".join(cfg.files)]

    args += ["-o", cfg.output]
    if cfg.context:
        args += ["--context", cfg.context]
    if cfg.timeout:
        args += ["--timeout", cfg.timeout]
    if cfg.providers:
        args += ["--providers", cfg.providers]
    if cfg.image_configs:
        args += ["--image-configs", cfg.image_configs]

    def only(cmds: tuple[str, ...], name: str, flag_args: list[str]) -> None:
        if cfg.command in cmds:
            args.extend(flag_args)
        else:
            warnings.append(f"`{name}` does nothing for {cfg.command} simulate, so it was ignored.")

    if cfg.skip_plan:
        only(RENDERING, "skip-plan", ["--skip-plan"])
    if cfg.ignore_paths:
        only(RENDERING, "ignore-paths", ["--ignore-paths", ",".join(cfg.ignore_paths)])
    if cfg.function_credentials:
        only(RENDERING, "function-credentials", ["--function-credentials", cfg.function_credentials])
    if cfg.render_crossplane_version:
        only(RENDERING, "render-crossplane-version", ["--crossplane-version", cfg.render_crossplane_version])
    if cfg.namespace:
        only(SELECTING, "namespace", ["--namespace", cfg.namespace])
    if cfg.names:
        only(SELECTING, "names", ["--name", ",".join(cfg.names)])

    args += cfg.extra_args
    return args, warnings


# --------------------------------------------------------------------------
# Rendering


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text)


# Header symbols the plan printer uses, and the diff-block marker each gets:
# + is green, - is red, ! is orange, and a space is uncolored.
HEADER = re.compile(r"^(\s*)\[(\+|~|-/\+|-|!|\?|=)\] .*?(?:\((\w[\w-]*)[,)])?\s*$")
HEADER_MARK = {"+": "+", "-": "-", "~": "!", "-/+": "-", "!": "-", "?": "!", "=": " "}
# The CLI prints [?] for an approximate result whatever its action, so color
# those by the action in parentheses instead.
ACTION_MARK = {"create": "+", "update": "!", "replace": "-", "delete": "-", "no-op": " ", "error": "-"}
FIELD = re.compile(r"^(\s*)([~+!-]) \S")
FIELD_MARK = {"+": "+", "-": "-", "~": "!", "!": "!"}


MULTILINE_CHANGE = re.compile(r'^(\s*)~ ([^:]+): (".*)$')


def expand_multiline(line: str) -> tuple[str, list[tuple[str, str]]] | None:
    """Turns a plan line that changes a multi-line string, such as a
    go-templating template, into a line diff of the string. The plan prints
    both values whole on one line, which is unreadable for long strings.

    Returns the replacement for the plan line, and the diff as (kind, text)
    pairs where kind is "+", "-", " " or "@@" (a hunk's line range). Returns
    None for any other line."""
    m = MULTILINE_CHANGE.match(line)
    if not m:
        return None
    indent, path, rest = m.groups()
    dec = json.JSONDecoder()
    try:
        old, i = dec.raw_decode(rest)
        if not rest.startswith(" -> ", i):
            return None
        new, j = dec.raw_decode(rest, i + 4)
    except ValueError:
        return None
    if not (isinstance(old, str) and isinstance(new, str)) or ("\n" not in old and "\n" not in new):
        return None
    head = f"{indent}~ {path}: (multi-line string){rest[j:]}"
    diff = []
    for d in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=2):
        if d.startswith(("---", "+++")):
            continue
        diff.append(("@@", d) if d.startswith("@@") else (d[0], d[1:]))
    return head, diff


def expand_plan(text: str) -> str:
    """Expands multi-line string changes in a plan, without coloring it."""
    out = []
    for line in text.splitlines():
        if not (expanded := expand_multiline(line)):
            out.append(line)
            continue
        head, diff = expanded
        pad = " " * (len(head) - len(head.lstrip()) + 4)
        out.append(head)
        out += [f"{pad}{text}" if kind == "@@" else f"{pad}{kind} {text}" for kind, text in diff]
    return "\n".join(out)


def colorize_plan(text: str) -> str:
    """Moves each plan line's change marker to column 0, where GitHub's diff
    highlighter colors it. Composite headings become purple @@ lines."""
    out = []
    for line in text.splitlines():
        if expanded := expand_multiline(line):
            head, diff = expanded
            pad = " " * (len(head) - len(head.lstrip()) + 4)
            out.append(f"! {head}")
            out += [text if kind == "@@" else f"{kind} {pad}{text}" for kind, text in diff]
            continue
        if m := HEADER.match(line):
            mark = HEADER_MARK[m.group(2)]
            if m.group(2) == "?" and m.group(3) in ACTION_MARK:
                mark = ACTION_MARK[m.group(3)]
            out.append(f"{mark} {line}")
        elif m := FIELD.match(line):
            mark = "-" if "# forces replacement" in line else FIELD_MARK[m.group(2)]
            out.append(f"{mark} {line}")
        elif line.startswith("XR: ") or line.startswith("Claim: "):
            out.append(f"@@ {line} @@")
        else:
            out.append(f"  {line}" if line else "")
    return "\n".join(out)


DIFF_HEADER = re.compile(r"^(\+\+\+|---|~~~) (\S.*)$")
DIFF_HEADER_WORD = {"+++": "added", "---": "removed", "~~~": "modified"}
SECTION = re.compile(r"^=== (.+) ===$")


def colorize_diff(text: str) -> str:
    """Keeps the +/- line prefixes the diff printer already uses, and turns
    resource headings into purple @@ lines."""
    out = []
    for line in text.splitlines():
        if m := DIFF_HEADER.match(line):
            out.append(f"@@ {m.group(2)} ({DIFF_HEADER_WORD[m.group(1)]}) @@")
        elif m := SECTION.match(line):
            out.append(f"@@ {m.group(1)} @@")
        elif line == "---":
            out.append("")
        else:
            out.append(line)
    return "\n".join(out)


SYMBOLS = {"create": "+", "update": "~", "replace": "-/+", "delete": "-", "no-op": "="}


def format_value(v: dict | None) -> str:
    if not v:
        return "null"
    if v.get("sensitive"):
        return "(sensitive value)"
    if v.get("unknown"):
        return "(known after apply)"
    if v.get("unresolved"):
        return "(unresolved)"
    return json.dumps(v.get("value"), sort_keys=True)


def ref_name(ref: dict) -> str:
    group = ref.get("apiVersion", "").split("/")[0] if "/" in ref.get("apiVersion", "") else ""
    kind = f"{ref.get('kind', '?')}.{group}" if group else ref.get("kind", "?")
    name = f"{ref['namespace']}/{ref.get('name', '')}" if ref.get("namespace") else ref.get("name", "")
    return f"{kind} {name}"


def plan_from_json(result: dict) -> str:
    """Prints the changes in a structured result like the plan output does,
    grouped under the composite resource each belongs to."""
    groups: dict[str, list[str]] = {}
    for p in result.get("plans") or []:
        action = p.get("action") or ("error" if p.get("error") else "no-op")
        if action == "no-op" and not p.get("error"):
            continue
        composite = p.get("composite")
        heading = f"XR: {ref_name(composite)}" if composite else ""
        indent = "  " if composite else ""
        lines = groups.setdefault(heading, [])
        symbol = "!" if p.get("error") else SYMBOLS.get(action, "?")
        extra = ", approximate" if p.get("approximate") else ""
        lines.append(f"{indent}[{symbol}] {ref_name(p)} ({'error' if p.get('error') else action}{extra})")
        if p.get("error"):
            lines.append(f"{indent}    {p['error']}")
        for c in p.get("changes") or []:
            note = "  # forces replacement" if c.get("requiresReplace") else ""
            actual, planned = c.get("actual"), c.get("planned")
            if actual and planned:
                lines.append(f"{indent}    ~ {c['path']}: {format_value(actual)} -> {format_value(planned)}{note}")
            elif planned:
                lines.append(f"{indent}    + {c['path']}: {format_value(planned)}{note}")
            elif actual:
                lines.append(f"{indent}    - {c['path']}: {format_value(actual)}{note}")
            else:
                lines.append(f"{indent}    ! {c['path']}: (value not reported){note}")
    out = []
    for heading, lines in groups.items():
        if heading:
            out.append(heading)
        out += lines
        out.append("")
    return "\n".join(out).rstrip()


# Progress and klog info lines the CLI writes to stderr.
NOISE = re.compile(r"^(Pulling |✓ |Simulating changes|Building |Loading |I\d{4} \d\d:\d\d:\d\d)")


def messages(stderr: str) -> str:
    """Returns the warnings and errors from stderr, without progress lines."""
    return "\n".join(l for l in strip_ansi(stderr).splitlines() if l.strip() and not NOISE.match(l.strip()))


SUMMARY_LINE = re.compile(
    r"^Plan: (\d+) to add, (\d+) to change, (\d+) to destroy(?:, (\d+) requires? replacement)?"
)


def parse_summary(output: str, text: str) -> dict | None:
    """Returns change counts from a json result or a plan's summary line."""
    if output == "json":
        try:
            return json.loads(text).get("summary")
        except (ValueError, AttributeError):
            return None
    for line in text.splitlines():
        if m := SUMMARY_LINE.match(line.strip()):
            return {
                "create": int(m.group(1)),
                "update": int(m.group(2)),
                "destroy": int(m.group(3)),
                "replace": int(m.group(4) or 0),
            }
    # -o diff prints "Summary: 1 added, 2 modified, 1 removed" per section;
    # add them up.
    counts, found = {"create": 0, "update": 0, "destroy": 0, "replace": 0}, False
    for line in text.splitlines():
        if line.startswith("Summary: "):
            for n, word in re.findall(r"(\d+) (added|modified|removed|replaced)", line):
                key = {"added": "create", "modified": "update", "removed": "destroy", "replaced": "replace"}[word]
                counts[key] += int(n)
                found = True
    return counts if found else None


def code_block(text: str, lang: str) -> str:
    # A fence longer than any backtick run in the text can't be closed early.
    longest = max((len(r) for r in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def truncate(text: str, limit: int) -> tuple[str, int]:
    """Cuts text to at most limit characters on a line boundary, and returns
    how many lines were dropped."""
    if len(text) <= limit:
        return text, 0
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut, text.count("\n") - cut.count("\n")


@dataclass
class Report:
    command: str
    output: str
    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str
    cli_version: str = ""
    title: str = ""
    colors: bool = True
    run_url: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def status(self) -> tuple[str, str, str]:
        return STATUSES.get(self.exit_code, ("error", "❌", f"Exited with code {self.exit_code}"))

    def body_block(self) -> tuple[str, str, str]:
        """Returns (label, language, text) for the main output block."""
        out = strip_ansi(self.stdout).rstrip()
        if self.exit_code == 80:
            # The CLI prints its usage text on a flag error; the message on
            # stderr is the useful part.
            return "Usage", "text", ""
        if self.output == "json":
            try:
                rendered = plan_from_json(json.loads(out))
            except ValueError:
                rendered = ""
            if rendered:
                return "Changes", "diff" if self.colors else "text", colorize_plan(rendered) if self.colors else rendered
            return "Result", "json", out
        if self.output == "yaml":
            return "Result", "yaml", out
        if not self.colors:
            return self.output.capitalize(), "text", expand_plan(out) if self.output == "plan" else out
        if self.output == "diff":
            return "Diff", "diff", colorize_diff(out)
        return "Plan", "diff", colorize_plan(out)

    def render(self, limit: int, marker: str = "") -> str:
        key, icon, headline = self.status
        title = self.title or f"Crossplane {self.command} simulate"
        parts = [marker] if marker else []
        parts.append(f"### {icon} {title}: {headline}")

        summary = parse_summary(self.output, strip_ansi(self.stdout))
        if summary:
            cols = [("create", "➕ Create"), ("update", "✏️ Update"), ("replace", "♻️ Replace"), ("destroy", "🗑️ Destroy")]
            if self.output == "json":
                cols += [("noop", "No-op"), ("errored", "Errors")]
            parts.append("| " + " | ".join(h for _, h in cols) + " |")
            parts.append("|" + "---|" * len(cols))
            parts.append("| " + " | ".join(str(summary.get(k, 0)) for k, _ in cols) + " |")
            health = summary.get("health") or {}
            unhealthy = {k: v for k, v in health.items() if v}
            if unhealthy:
                parts.append("")
                parts.append("**Health before apply:** " + ", ".join(f"{v} {k}" for k, v in unhealthy.items()))

        meta = [f"`crossplane {shlex.join(self.argv)}`", f"exit {self.exit_code}"]
        if self.cli_version:
            meta.append(f"CLI {self.cli_version}")
        if self.run_url:
            meta.append(f"[workflow run]({self.run_url})")
        parts += ["", " · ".join(meta), ""]

        for w in self.warnings:
            parts.append(f"> [!WARNING]\n> {w}\n")
        if self.output == "json":
            try:
                notes = json.loads(self.stdout).get("notes") or []
            except (ValueError, AttributeError):
                notes = []
            for n in notes:
                parts.append(f"> [!NOTE]\n> {n}\n")

        label, lang, text = self.body_block()
        stderr = messages(self.stderr)
        # Leave room for everything else, and give stderr at most a quarter.
        used = sum(len(p) + 1 for p in parts) + 600
        stderr, stderr_cut = truncate(stderr, max(1000, (limit - used) // 4))
        text, cut = truncate(text, max(1000, limit - used - len(stderr)))

        if text:
            # Raw json and yaml are long, so they start collapsed.
            opened = "" if label == "Result" else " open"
            parts.append(f"<details{opened}><summary>{label}</summary>\n")
            parts.append(code_block(text, lang))
            if cut:
                parts.append(f"\n_{cut} more lines were cut. See the full output in the job log or summary._")
            parts.append("\n</details>\n")
        elif self.exit_code == 0:
            parts.append("_Nothing to show._\n")

        if stderr:
            n = len(stderr.splitlines())
            opened = " open" if self.exit_code in ERROR_CODES else ""
            parts.append(f"<details{opened}><summary>Messages ({n} line{'s' if n != 1 else ''})</summary>\n")
            parts.append(code_block(stderr, "text"))
            if stderr_cut:
                parts.append(f"\n_{stderr_cut} more lines were cut._")
            parts.append("\n</details>\n")
        return "\n".join(parts).rstrip() + "\n"


# --------------------------------------------------------------------------
# GitHub


class GitHub:
    def __init__(self, token: str, repo: str, api: str = "https://api.github.com"):
        self.token, self.repo, self.api = token, repo, api.rstrip("/")

    def request(self, method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            f"{self.api}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "crossplane-simulate-action",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            return json.loads(data) if data else None

    def find_comment(self, pr: int, marker: str) -> dict | None:
        page = 1
        while True:
            comments = self.request("GET", f"/repos/{self.repo}/issues/{pr}/comments?per_page=100&page={page}")
            for c in comments:
                if (c.get("body") or "").startswith(marker):
                    return c
            if len(comments) < 100:
                return None
            page += 1

    def upsert(self, pr: int, marker: str, body: str, mode: str, create: bool) -> str | None:
        existing = self.find_comment(pr, marker) if mode in ("update", "recreate") else None
        if existing and mode == "update":
            return self.request("PATCH", f"/repos/{self.repo}/issues/comments/{existing['id']}", {"body": body})["html_url"]
        if existing and mode == "recreate":
            self.request("DELETE", f"/repos/{self.repo}/issues/comments/{existing['id']}")
            create = True
        if not create:
            return None
        return self.request("POST", f"/repos/{self.repo}/issues/{pr}/comments", {"body": body})["html_url"]


def pr_number() -> int | None:
    if n := env("PR_NUMBER"):
        return int(n)
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            event = json.load(f)
    except (KeyError, OSError, ValueError):
        return None
    if pr := event.get("pull_request"):
        return pr.get("number")
    issue = event.get("issue") or {}
    if issue.get("pull_request"):
        return issue.get("number")
    return None


# --------------------------------------------------------------------------
# Main


def set_output(name: str, value: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def annotate(level: str, message: str) -> None:
    print(f"::{level}::{message}", flush=True)


def run(argv: list[str], extra_env: dict[str, str]) -> tuple[int, str, str]:
    binary = os.environ.get("CROSSPLANE_BIN") or "crossplane"
    print(f"::group::crossplane {shlex.join(argv)}", flush=True)
    proc = subprocess.run([binary, *argv], capture_output=True, text=True, env={**os.environ, **extra_env})
    # Print the output as the CLI wrote it; Actions logs render its colors.
    sys.stdout.write(proc.stdout)
    sys.stdout.write(proc.stderr)
    print("::endgroup::", flush=True)
    return proc.returncode, proc.stdout, proc.stderr


def main() -> int:
    try:
        cfg = Config.from_env()
        argv, warnings = build_args(cfg)
        fail_on = {f.lower() for f in split_list(env("FAIL_ON", "error"))}
        bad = fail_on - {"error", "changes", "failing", "none"}
        if bad:
            raise ConfigError(f"fail-on takes error, changes, failing or none, not {', '.join(sorted(bad))}")
        comment_when = (env("COMMENT") or "always").lower()
        if comment_when not in ("always", "changes", "never"):
            raise ConfigError(f"comment must be always, changes or never, not {comment_when!r}")
        mode = (env("COMMENT_MODE") or "update").lower()
        if mode not in ("update", "recreate", "new"):
            raise ConfigError(f"comment-mode must be update, recreate or new, not {mode!r}")
    except ConfigError as e:
        annotate("error", str(e))
        set_output("status", "invalid-input")
        return 1

    for w in warnings:
        annotate("warning", w)

    tmp = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "crossplane-simulate")
    os.makedirs(tmp, exist_ok=True)
    key = env("COMMENT_KEY") or f"{cfg.command}:{env('WORKING_DIRECTORY') or '.'}:{cfg.project_file if cfg.command == 'project' else ','.join(cfg.files)}"
    slug = hashlib.sha256(key.encode()).hexdigest()[:12]

    extra_env = {}
    if kubeconfig := os.environ.get("INPUT_KUBECONFIG", ""):
        path = os.path.join(tmp, f"kubeconfig-{slug}")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(kubeconfig)
        extra_env["KUBECONFIG"] = path

    code, stdout, stderr = run(argv, extra_env)

    ext = {"plan": "txt", "diff": "diff"}.get(cfg.output, cfg.output)
    out_file = os.path.join(tmp, f"simulate-{slug}.{ext}")
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(strip_ansi(stdout) if cfg.output in ("plan", "diff") else stdout)

    status = STATUSES.get(code, ("error",))[0]
    set_output("exit-code", str(code))
    set_output("status", status)
    set_output("has-changes", str(code in (3, 7)).lower())
    set_output("has-failing", str(code in (4, 7)).lower())
    set_output("output-file", out_file)

    server, repo, run_id = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    report = Report(
        command=cfg.command,
        output=cfg.output,
        argv=argv,
        exit_code=code,
        stdout=stdout,
        stderr=stderr,
        cli_version=os.environ.get("CROSSPLANE_CLI_VERSION", ""),
        title=env("TITLE"),
        colors=truthy(env("COLORS", "true")),
        run_url=f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else "",
        warnings=warnings,
    )

    if truthy(env("JOB_SUMMARY", "true")) and (path := os.environ.get("GITHUB_STEP_SUMMARY")):
        with open(path, "a", encoding="utf-8") as f:
            f.write(report.render(SUMMARY_LIMIT) + "\n")

    if comment_when != "never":
        pr = pr_number()
        token = os.environ.get("INPUT_GITHUB_TOKEN", "")
        if pr is None:
            print("Not a pull request event and no pr-number given, so no comment was posted.")
        elif not token or not repo:
            annotate("warning", "No github-token or repository, so no comment was posted.")
        else:
            marker = f"<!-- crossplane-simulate:{slug} -->"
            create = comment_when == "always" or code != 0
            try:
                gh = GitHub(token, repo, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
                url = gh.upsert(pr, marker, report.render(COMMENT_LIMIT, marker), mode, create)
                if url:
                    print(f"Comment: {url}")
                    set_output("comment-url", url)
            except urllib.error.HTTPError as e:
                hint = " The token needs `pull-requests: write`; pull requests from forks get a read-only token." if e.code in (403, 404) else ""
                annotate("warning", f"Couldn't post the pull request comment: HTTP {e.code} {e.reason}.{hint}")
            except urllib.error.URLError as e:
                annotate("warning", f"Couldn't post the pull request comment: {e.reason}")

    _, _, headline = report.status
    failed = (
        ("error" in fail_on and code not in (0, 3, 4, 7))
        or ("changes" in fail_on and code in (3, 7))
        or ("failing" in fail_on and code in (4, 7))
    )
    if failed:
        annotate("error", f"crossplane {cfg.command} simulate: {headline} (exit {code})")
        return 1
    print(f"crossplane {cfg.command} simulate: {headline} (exit {code})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
