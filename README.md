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
