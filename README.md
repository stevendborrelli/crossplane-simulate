# crossplane-simulate

A GitHub Action that previews what applying Crossplane changes would do, like
`terraform plan`, and posts the result to the pull request.

It runs one of the Crossplane CLI's simulate commands (CLI v2.6.0 or later)
against a live control plane:

| `command` | Runs | Simulates |
|---|---|---|
| `resource` | `crossplane resource simulate` | Managed resources, planned by the provider itself, including replacements |
| `xr` | `crossplane xr simulate` | Composite resources or claims, rendered with the cluster's Compositions and functions |
| `composition` | `crossplane composition simulate` | Changed Compositions, against every composite resource that uses them |
| `project` | `crossplane project simulate` | A Crossplane project's Compositions and embedded functions |

Simulate never changes the cluster. It does send server-side dry-run requests,
so the identity it runs as needs `create` and `patch` on the resources it
renders, and read access to Crossplane's resources.

## What the comment looks like

The action keeps one comment per simulate step up to date on the pull request:

````markdown
### 🟡 Apps: Changes found
| ➕ Create | ✏️ Update | ♻️ Replace | 🗑️ Destroy |
|---|---|---|---|
| 1 | 2 | 0 | 0 |

`crossplane xr simulate -f apps/ -o plan` · exit 3 · CLI v2.6.0-rc.1 · workflow run

▼ Plan
```diff
@@ XR: App.demo.example.org team-a/checkout @@
!   [~] App.demo.example.org team-a/checkout (update)
        spec:
!         ~ cache: false -> true
!         ~ size: "small" -> "large"

+   [+] NopResource.nop.crossplane.io team-a/checkout-cache (create)
          forProvider:
            fields:
+             + engine: "redis"
+             + nodes: 3

!   [~] NopResource.nop.crossplane.io team-a/checkout-database (update)
          forProvider:
            fields:
!             ~ instanceClass: "db.small" -> "db.xlarge"
!             ~ storageGB: 20 -> 500
```
````

See the [demo repository](https://github.com/stevendborrelli/crossplane-simulate-demo/pulls)
for live examples of each command and output format, run against
[provider-nop](https://github.com/crossplane-contrib/provider-nop) on a kind
cluster.

### Colors

GitHub comments can't show terminal colors, so with `colors: true` (the
default) the action prints the output in a `diff` code block. It moves each
line's change marker to the start of the line, where GitHub colors it:

| Line | Color |
|---|---|
| Creates, additions (`[+]`, `+`) | green |
| Deletes, removals, errors, replacements and fields that force one (`[-]`, `[-/+]`, `[!]`, `-`, `# forces replacement`) | red |
| Updates (`[~]`, `~`) | orange |
| Composite resource and diff headings | purple |

The job log keeps the CLI's own colors. Set `colors: false` for plain text.

## Output formats

| `output` | Commands | In the comment |
|---|---|---|
| `plan` (default) | all | The field-level plan, colored, with a change-count table |
| `diff` | `xr`, `composition`, `project` | A line diff of each changed manifest, colored |
| `json` | all | A change-count table, a health line, the changes as a colored plan, and the raw JSON (collapsed) |
| `yaml` | all | The raw YAML (collapsed) |

Whatever the format, the full output is saved to a file; its path is in the
`output-file` output, ready for `actions/upload-artifact`.

## Usage

The action needs a kubeconfig for the control plane, and Docker on the runner
to run functions and provider diff servers. GitHub-hosted Ubuntu runners have
Docker.

### Composite resources on GKE

```yaml
name: simulate
on:
  pull_request:
    paths: ["examples/**", "apis/**"]

permissions:
  contents: read
  id-token: write       # for Workload Identity Federation
  pull-requests: write  # to comment

jobs:
  simulate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - uses: google-github-actions/auth@v2
        with:
          workload_identity_provider: ${{ vars.WIF_PROVIDER }}
          service_account: ${{ vars.WIF_SERVICE_ACCOUNT }}

      - uses: google-github-actions/get-gke-credentials@v2
        with:
          cluster_name: ${{ vars.GKE_CLUSTER }}
          location: ${{ vars.GKE_LOCATION }}

      - uses: stevendborrelli/crossplane-simulate-action@v0.1.0
        with:
          command: xr
          files: examples/
```

### The other commands

```yaml
# Managed resources, planned by their providers.
- uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: resource
    files: |
      managed/bucket.yaml
      managed/service-account.yaml

# Changed Compositions, for the composite resources in one namespace.
- uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: composition
    files: apis/
    namespace: team-a
    output: diff

# A project, plus an example composite resource for a new Composition.
- uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: project
    project-file: crossplane-project.yaml
    files: examples/my-database.yaml
    output: json
```

### Several simulations in one pull request

Each step keeps its own comment, keyed by command, working directory and
files. Set `comment-key` and `title` when that isn't enough to tell them apart:

```yaml
- uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: xr
    files: examples/
    context: staging
    comment-key: staging
    title: Staging

- uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: xr
    files: examples/
    context: production
    comment-key: production
    title: Production
    fail-on: error,changes  # block merging while production would change
```

### Gating

The step fails on simulation errors by default. Use `fail-on` to also fail on
changes or on resources that were failing before apply, or `none` to never
fail and decide in a later step from the outputs:

```yaml
- id: sim
  uses: stevendborrelli/crossplane-simulate-action@v0.1.0
  with:
    command: xr
    files: examples/
    fail-on: none

- if: steps.sim.outputs.has-changes == 'true'
  run: echo "Simulation found changes; see ${{ steps.sim.outputs.comment-url }}"
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `command` | (required) | `resource`, `xr`, `composition` or `project` |
| `files` | | Files or directories, separated by commas or newlines. `-f` for resource, xr and composition (required); `--resource-file` for project |
| `project-file` | `crossplane-project.yaml` | Project file, for `project` |
| `output` | `plan` | `plan`, `diff` (not `resource`), `json` or `yaml` |
| `context` | current context | Kubernetes context to simulate against |
| `kubeconfig` | | Kubeconfig contents, if the runner has none yet |
| `namespace` | | `composition`, `project`: only composites in this namespace |
| `names` | | `composition`, `project`: only these `[namespace/]name` composites |
| `skip-plan` | `false` | `xr`, `composition`, `project`: show only the cluster diff; don't run provider diff servers |
| `providers` | | Provider manifests to run as diff servers, instead of discovering them from the cluster |
| `image-configs` | | ImageConfig manifests that rewrite package paths for pulls |
| `ignore-paths` | | `xr`, `composition`, `project`: paths to leave out of diffs |
| `function-credentials` | | `xr`, `composition`, `project`: Secrets to pass to functions |
| `render-crossplane-version` | | `xr`, `composition`, `project`: Crossplane version that renders |
| `timeout` | `2m` | Max time to simulate one resource |
| `args` | | Extra arguments, split like a shell would, such as `--compact --eventual-state` |
| `working-directory` | `.` | Directory to run in |
| `version` | `v2.6.0-rc.1` | Crossplane CLI version, installed with [setup-crossplane-action](https://github.com/crossplane-contrib/setup-crossplane-action) |
| `channel` | `stable` | Crossplane CLI release channel |
| `checksum` | | SHA-256 of the CLI binary for the runner's platform; defaults to the published `.sha256` file |
| `cache` | `true` | Cache the CLI binary with `actions/cache` |
| `comment` | `always` | `always`, `changes` (only when there are changes, failing resources or errors; an existing comment is still updated) or `never` |
| `comment-mode` | `update` | `update` edits the previous comment, `recreate` replaces it at the bottom of the thread, `new` always adds one |
| `comment-key` | command, directory and files | Keeps several steps' comments apart |
| `title` | `Crossplane <command> simulate` | Comment and summary heading |
| `colors` | `true` | Color the comment with a `diff` code block |
| `job-summary` | `true` | Write the result to the job summary |
| `pr-number` | from the event | Pull request to comment on |
| `github-token` | `github.token` | Token for commenting; needs `pull-requests: write` |
| `fail-on` | `error` | Comma-separated: `error`, `changes`, `failing`, or `none` |

## Outputs

| Output | Description |
|---|---|
| `exit-code` | The CLI's exit code |
| `status` | `no-changes` (0), `error` (1), `validation-error` (2), `changes` (3), `failing` (4), `changes-and-failing` (7), `invalid-flags` (80) or `interrupted` (130) |
| `has-changes` | `true` for exit code 3 or 7 |
| `has-failing` | `true` for exit code 4 or 7 |
| `output-file` | The command's full output |
| `comment-url` | The pull request comment, when one was posted |

## Notes

- Simulate is alpha in the Crossplane CLI, and its output may change between
  releases. Pin `version`.
- Pull requests from forks get a read-only `GITHUB_TOKEN`, so the action can't
  comment on them. It warns and still writes the job summary.
- Comments are limited to 65,536 characters. The action cuts long output and
  points to the job summary and log, which have it in full.
- Private provider or function packages need pull credentials on the runner,
  for example from `docker login`, or `image-configs` pointing at a mirror.

## Development

```sh
python3 -m unittest discover -s tests -v
```
