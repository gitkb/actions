# actions
Reusable GitHub Actions and workflows for GitKB projects

## Observe repeated CI

`observe-ci` measures how often an ordinary main push repeats a successful
same-repository PR run. It **never authorizes skipping CI**. It has no verdict
output and does not download, execute or promote PR artifacts.

Use a separate GitHub-hosted job after the measured jobs. Give it only
`actions: read`, `contents: read` and `pull-requests: read`. No repository
secrets are needed. Keep all required jobs independent of the observer.
Pin the action to a reviewed full commit ID. See the [example](.github/workflows/ci.yml)
for the event filter and inputs. The example checks out this action for its
own tests. External callers should invoke the pinned action directly without
checking out application code.

- Supply the same JSON plan and job map on both events. The map pairs stable
  IDs with exact, fully qualified GitHub job names, including matrix suffixes.
- Set `revision` to the immutable revision of the workflow defining the jobs.
  In a reusable workflow use `job.workflow_sha`. A local caller's
  `github.workflow_sha` normally changes across a squash and will conservatively
  report a mismatch. The optional `workflow` is the PR workflow filename.
  Set `recorder-job` to the full PR job name (default `observe`), including
  reusable workflow prefixes. A skipped recorder or
  skipped parent workflow is excluded immediately. An unfinished run with
  no listed recorder gets the same bounded wait as a pending recorder.
  Afterward only a confirmed pending recorder can hold up an existing
  successful observation. Without a successful record, an unlisted recorder
  is reported separately.
- Use the normal event checkout. The observer records the PR event merge SHA,
  not a measurement of a job's working directory. A checkout override needs
  separate instrumentation.

### Record v1

The PR job writes a 14-day JSON artifact in the calling repository. Its name
is `ci-observation-v1-<merge SHA>-<SHA256 of canonical JSON>`. The record binds
the repository, PR number, run, attempt, tested SHA, ordered base and head,
tree, workflow revision, plan and job-map digest, and runner labels by lane.
Canonical JSON uses Python's sorted keys, ASCII escapes and compact separators.
The main job recomputes the name using GitHub's commit and attempt metadata
and reports matched lanes, fresh results and runner seconds in its summary.
Comparison requires a single push commit and exactly one unexpired observation
from successful first attempts. Successful jobs without a record do not count.
If a matching PR run is unfinished, the diagnostic checks up to three times
at ten-second intervals. Remaining pending runs are reported separately from
missing records. Missing commits, mismatches, ambiguity and API errors leave CI running.

Artifact names can be chosen by PR jobs. Matching metadata cannot prove
provenance, exact tool versions, environment equivalence or artifact availability.
Treat observations as diagnostics only. Do not use them as a required check.
Run tests with `python3 -IB -m unittest discover -s observe-ci -v`.

## Install locked pnpm dependencies

After checkout, use `gitkb/actions/pnpm-install@<reviewed commit SHA>` with
`node-version`. Set `packageManager` in the project's package.json and commit
pnpm-lock.yaml. The action uses the repository's registry configuration and
does a frozen install without restoring a dependency cache.

This action accepts no registry credentials. It runs project configuration
and lifecycle scripts. Use a clean runner and keep tokens out of the job
environment, checkout and package manager configuration.

For private dependencies, have the caller populate the pnpm store first.
Use a trusted checkout and trusted install-time code for any authenticated
operation. Bind reads to an explicitly approved HTTPS registry in a temporary
workflow-owned user configuration. Remove the configuration and credentials
before checking out PR code or calling this action.

Use the same exact pnpm version for both phases. Set `npm_config_store_dir`
for pnpm 9 and 10, or `pnpm_config_store_dir` for [pnpm 11](https://github.com/pnpm/pnpm/releases/tag/v11.0.0).
Use the same absolute directory in both steps, for example
`${{ runner.temp }}/pnpm-store` on the same runner. Keep it outside the
checkout and outside `~/setup-pnpm`. Setup can replace that directory and
change the default store location. See the [offline smoke test](.github/workflows/ci.yml)
for a prefetch followed by a frozen install using only the shared store.

The smoke test covers pnpm 9.15.9 and a public dependency. For pnpm 11,
a populated store alone cannot guarantee a credential-free install.
When lockfile verification applies, verify the **same trusted lockfile**
under the same verification policy before removing credentials, and retain
the verification record as well as the store. A PR that changes the lockfile,
even by removing a public dependency, can invalidate that record. pnpm may
then request authenticated registry metadata for a remaining private tarball.
A base-only prefetch cannot guarantee success for such PRs. If verification
requires fresh authentication, stop and use a trusted update process. Keep
credentials out of PR execution and leave integrity checks enabled.

### Optional checkout and runtime comparison

A trusted push observer can pass a JSON string as `policy`. Keep this
policy outside both caller files it pins. Embedding a caller's own blob
ID in that file would change its ID. Review the final caller files, obtain
their Git blob IDs and store the JSON in an owner-controlled Actions
configuration variable. Do not embed a reusable workflow’s own commit
ID in the workflow either.

Add this input to the pinned observer step alongside the usual plan, jobs,
revision and recorder settings:

```yaml
with:
  policy: ${{ vars.CI_OBSERVATION_POLICY }}
```

An unset or empty policy collects v1 only. This additional comparison runs
after fresh jobs. It has no skip output. It uses the same three read grants
and runs no code from the observed tree.

The source PR must contain exactly one commit. A squash of a multi-commit
PR is ineligible even if the push to main contains only one commit. The
source run must be on its first attempt, finish strictly before merge and
identify the triggering PR in its workflow path.

Example policy for one pair of jobs (replace the placeholders with actual IDs):

```json
{
  "version": 1,
  "repository": "example/project",
  "plan": "<64 lowercase hex digits>",
  "runner": "ubuntu-24.04",
  "pr": {
    "path": ".github/workflows/ci.yml",
    "blob": "<reviewed Git blob SHA>",
    "workflows": ["example/shared/.github/workflows/test.yml"]
  },
  "main": {
    "path": ".github/workflows/main.yml",
    "blob": "<reviewed Git blob SHA>",
    "workflows": ["example/shared/.github/workflows/test.yml"]
  },
  "checkout": "Run actions/checkout@<pinned revision>",
  "install": "Install",
  "commands": {"tests": "Test"}
}
```

Compute `plan` by applying the v1 digest to the JSON array of the parsed
settings and paired job map. Include every reviewed reusable workflow on
each execution path. The workflow set must match exactly, including nested calls.
List paths at the supplied immutable `revision` in `workflows`. For any other
dependency add a `pinned` object beside `workflows`, mapping its full path
without an @ suffix to its reviewed 40-character SHA. Use `"workflows": []`
when all references are explicitly pinned or all jobs run inline. An empty
combined set matches only an explicitly empty list from GitHub. Unexpected
paths, duplicates and different revisions refuse comparison. Review caller
content at the pinned blob IDs, including
event filters, checkout, commands, matrix and output requirements. The
reviewed caller must use fixed step names.
An unlisted or changed caller requires fresh review before updating policy.

Each observed job must report the following successful steps in order:

1. The pinned checkout from policy.
2. `Measure CI inputs` verifies the event SHA against HEAD and computes a
   SHA-256 over the lane's effective inputs before running project scripts.
3. `CI inputs v1 <40-hex checkout SHA> <64-hex inputs SHA-256>`. Publish
   this step only on a successful measurement. Never include credentials.
4. The install step and the lane's command step from policy.

The observer obtains these steps from the GitHub jobs API. It checks the
source and destination run identities, callers, workflow revisions, job
attempts, runner labels, checkout identities and measured inputs. The
source must have finished before merge. Missing, expired or ambiguous
evidence cannot produce an agreement. A job-specific difference leaves the
other measurements visible. A workflow or run mismatch rejects the pair.

The result is diagnostic. It relies on GitHub metadata, trusted runners and
the reviewed workflow implementing its stated measurements. It cannot
authenticate the uploader of a v1 artifact or prove hermetic execution.
Jobs can see different event data, external services or mutable software
after measurement. Keep required CI, artifact production and releases
independent of this report. Never treat an observation as an attestation.

A PR list can be derived from a shared branch or head SHA. Every strict
comparison requires the matching `@refs/pull/<number>/merge` suffix on the
source run’s workflow path. A bare path always prevents comparison, even
with a recorder. By default also require a unique matching PR entry with
the expected base and head. If GitHub drops that list after merge, supply
`association-recorder` equal to the full `recorder-job` name. This opts in
to a stricter recording contract, required even if the list survives.

In that isolated job, a step named `Confirm source PR` must check the
run's PR list while open, including the unique PR number, repository,
base, head, attempt and event ref. Only after a successful check emit a
successful step named `CI source v1 <run ID> refs/pull/<PR number>/merge <event SHA>`.
Use GitHub event values directly. Never run project code in this job.
The verifier reads both steps from the attempt-scoped jobs API, rejects
conflicting associations and requires the recorded event SHA to match
the observed checkout. Without either a direct association or this explicit
reviewed recording contract, an empty list always prevents comparison.
