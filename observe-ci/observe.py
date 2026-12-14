"""Compare *observations*, never authorize CI skips or read PR artifact contents."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode


class Unavailable(Exception):
    """No unique, complete observation."""


def require(condition, reason):
    if not condition:
        raise Unavailable(reason)


def one(items, reason):
    matches = list(items)
    require(len(matches) == 1, reason)
    return matches[0]


def positive_integer(value):
    # JSON booleans and floats can compare equal to integer IDs and counts.
    require(type(value) is int and value > 0, "invalid positive integer")
    return value


def sha(value):
    require(re.fullmatch("[0-9a-f]{40}", value), "invalid commit")
    return value


def api(path):
    result = subprocess.run(
        ["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + path],
        capture_output=True, timeout=20, check=True,
    )
    return json.loads(result.stdout)


def pages(path, field=None, **query):
    items = []
    for page in range(1, 11):
        response = api(path + "?" + urlencode(dict(query, per_page=100, page=page)))
        batch = response[field] if field else response
        require(isinstance(batch, list), "invalid page")
        items.extend(batch)
        if len(batch) < 100:
            if field:
                require(type(response["total_count"]) is int and len(items) == response["total_count"], "incomplete result")
            return items
    raise Unavailable("pagination limit")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def duration(job):
    def timestamp(key):
        return datetime.datetime.fromisoformat(job[key].replace("Z", "+00:00"))
    return int((timestamp("completed_at") - timestamp("started_at")).total_seconds())


def attempt_jobs(run):
    jobs = pages(f"actions/runs/{positive_integer(run)}/attempts/1/jobs", "jobs")
    require(all(isinstance(job, dict) and isinstance(job.get("name"), str)
                and job["name"].strip() for job in jobs), "incomplete job list: invalid job name")
    return jobs


def lanes(run, names, *, partial=False):
    jobs = attempt_jobs(run)
    require(names and len(set(names.values())) == len(names), "invalid lane map")
    resolved = {}
    for key, name in names.items():
        matches = [job for job in jobs if job["name"] == name]
        if partial and len(matches) != 1:
            resolved[key] = None
        else:
            resolved[key] = one(matches, "missing or ambiguous lane")
    return resolved


def check_commit(commit, parents):
    require([p["sha"] for p in commit["parents"]] == parents, "different parents")
    return sha(commit["tree"]["sha"])


def recorder_state(run, name):
    jobs = attempt_jobs(run["id"])
    recorders = [job for job in jobs if job["name"] == name]
    require(len(recorders) <= 1, "ambiguous recorder job")
    if not recorders:
        # A skipped reusable workflow is listed under its caller's name.
        if any(job["conclusion"] == "skipped" and name.startswith(job["name"] + " / ")
               for job in jobs):
            return "excluded"
        return "unlisted" if run["conclusion"] is None else "excluded"
    result = recorders[0]["conclusion"]
    if run["conclusion"] is None and result in (None, "success"):
        return "pending"
    return "completed" if result == "success" else "excluded"


def source_record(repo, workflow, head, recorder):
    require(re.fullmatch(r"[\w.-]+\.ya?ml", workflow), "invalid workflow")
    # A required gate can finish before its sibling recorder. Allow time for
    # GitHub to list jobs before deciding whether a run can record anything.
    for attempt in range(3):
        runs = pages(f"actions/workflows/{workflow}/runs", "workflow_runs",
                     event="pull_request", head_sha=head)
        states = {"completed": [], "pending": [], "unlisted": [], "excluded": []}
        for run in runs:
            if (positive_integer(run["run_attempt"]) == 1 and run["head_sha"] == head
                    and run["event"] == "pull_request"
                    and run["path"].partition("@")[0] == ".github/workflows/" + workflow
                    and (run.get("head_repository") or {}).get("full_name") == repo
                    and run["conclusion"] in (None, "success")):
                states[recorder_state(run, recorder)].append(positive_integer(run["id"]))
        if not states["pending"] and not states["unlisted"]:
            break
        if attempt < 2:
            time.sleep(10)
    if states["pending"]:
        raise Unavailable(f"pending PR observation after three checks (run {states['pending'][0]})")
    # A diagnostic can succeed without writing a record. Count observations,
    # not job conclusions. Ambiguity across or within runs remains ineligible.
    candidates = []
    for source in states["completed"]:
        records = pages(f"actions/runs/{source}/artifacts", "artifacts")
        for artifact in records:
            require(isinstance(artifact, dict) and isinstance(artifact.get("name"), str)
                    and artifact["name"].strip(), "incomplete artifact list")
            if artifact["name"].startswith("ci-observation-"):
                require(type(artifact.get("expired")) is bool, "unknown observation expiry")
                if not artifact["expired"]:
                    candidates.append((source, artifact))
    if states["unlisted"] and not candidates:
        raise Unavailable(f"PR recorder unlisted after three checks (run {states['unlisted'][0]})")
    return one(candidates, "no unique successful PR run with a live observation")


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate policy key")
    return result


def reviewed_run(policy, side, run_id, head, revision, repo):
    run = api(f"actions/runs/{run_id}")
    pr = side == "pr"
    caller = policy[side]
    require(positive_integer(run["id"]) == run_id and positive_integer(run["run_attempt"]) == 1 and
            run["event"] == ("pull_request" if pr else "push") and
            run["repository"]["full_name"] == run["head_repository"]["full_name"] == repo and
            run["head_sha"] == head and run["path"].partition("@")[0] == caller["path"],
            "unexpected run identity")
    if pr:
        require(run["status"] == "completed" and run["conclusion"] == "success",
                "source run not successful")
    else:
        require(run["head_branch"] == "main", "unexpected push branch")
    paths = caller["workflows"]
    require(isinstance(paths, list) and len(paths) == len(set(paths)),
            "invalid workflow policy")
    expected = dict.fromkeys(paths, revision)
    pinned = caller.get("pinned", {})
    require(isinstance(pinned, dict) and not expected.keys() & pinned.keys(),
            "ambiguous workflow policy")
    expected.update({path: sha(commit) for path, commit in pinned.items()})
    refs = run["referenced_workflows"]
    require(isinstance(refs, list), "incomplete workflow list")
    resolved = {r["path"].partition("@")[0]: sha(r["sha"]) for r in refs}
    require(len(resolved) == len(refs) and resolved == expected,
            "missing, duplicate, extra or changed workflow reference")
    return run


def reviewed_caller(caller, commits):
    path = caller["path"]
    require(re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", path), "invalid caller path")
    for commit in commits:
        blob = api(f"contents/{path}?ref={sha(commit)}")
        require(blob["type"] == "file" and blob["path"] == path and
                blob["sha"] == sha(caller["blob"]), "caller differs from reviewed policy")


def ordered(numbers):
    return all(type(n) is int and n > 0 for n in numbers) and numbers == sorted(set(numbers))


def confirm_source(run, evidence, recorder):
    """GitHub can drop the PR list after merge. Never infer a PR from head SHA."""
    number, source = evidence["pr"], evidence["run"]
    ref = run["path"].partition("@")[2]
    expected_ref = f"refs/pull/{number}/merge"
    # Neither an association list nor a recorder step establishes the trigger
    # independently. Never let a PR-selected artifact supply the missing ref.
    require(ref == expected_ref, "missing or conflicting source PR ref")
    pulls = run["pull_requests"]
    require(isinstance(pulls, list), "invalid source PR association")
    if pulls:
        linked = one(pulls, "ambiguous source PR association")
        require(positive_integer(linked["number"]) == number and linked["base"]["ref"] == "main" and
                linked["base"]["sha"] == evidence["base"] and
                linked["head"]["sha"] == evidence["head"], "conflicting source PR association")
    if not recorder:
        require(pulls, "missing source PR association")
        return

    # A reviewed, isolated recorder checks the same GitHub association while
    # the PR is open. Require its service-side step even if the list survives.
    jobs = attempt_jobs(source)
    job = one((j for j in jobs if j["name"] == recorder), "missing or ambiguous source recorder")
    require(positive_integer(job["run_id"]) == source and positive_integer(job.get("run_attempt", 1)) == 1 and
            job["head_sha"] == evidence["head"] and job["status"] == "completed" and
            job["conclusion"] == "success", "unsuccessful source recorder")
    check = one((s for s in job["steps"] if s["name"] == "Confirm source PR"),
                "missing or ambiguous source PR check")
    marker = one((s for s in job["steps"] if s["name"].startswith("CI source ")),
                 "missing or ambiguous source PR measurement")
    expected = f"CI source v1 {source} refs/pull/{number}/merge {evidence['tested']}"
    require(check["status"] == "completed" and check["conclusion"] == "success" and
            ordered([check["number"], marker["number"]]) and
            marker["name"] == expected and marker["status"] == "completed" and
            marker["conclusion"] == "success", "unconfirmed source PR association")


def check_job(job, run_id, head):
    # lanes() always queries attempts/1/jobs. Some responses omit run_attempt.
    require(positive_integer(job["run_id"]) == run_id and positive_integer(job.get("run_attempt", 1)) == 1 and
            job["head_sha"] == head and job["status"] == "completed", "incomplete job identity")
    require(job["conclusion"] in {"success", "failure", "cancelled", "timed_out", "skipped",
                                  "neutral", "stale", "action_required", "startup_failure"},
            "invalid job conclusion")


def record_labels(job, runner):
    labels = job.get("labels")
    if not isinstance(labels, list) or not labels or not all(
            isinstance(label, str) and label.strip() for label in labels):
        return [runner]
    return sorted(labels)


def fingerprint(job, checkout, policy, lane):
    require(job["conclusion"] == "success", "unsuccessful job")
    require(job["labels"] == [policy["runner"]], "unapproved runner")
    steps = job["steps"]

    def step(name):
        item = one((s for s in steps if s["name"] == name), "missing or ambiguous step")
        require(item["status"] == "completed" and item["conclusion"] == "success",
                "unsuccessful step")
        return item["number"]

    marker = one((s["name"] for s in steps if s["name"].startswith("CI inputs ")),
                 "missing or ambiguous measurement")
    match = re.fullmatch(r"CI inputs v1 ([0-9a-f]{40}) ([0-9a-f]{64})", marker)
    require(match and match[1] == checkout, "checkout or measurement format mismatch")
    order = [step(name) for name in (policy["checkout"], "Measure CI inputs", marker,
                                     policy["install"], policy["commands"][lane])]
    require(ordered(order),
            "unexpected execution order")
    return match[2]


def verify(policy, evidence, original, jobs, current, run):
    """Corroborate v1 against GitHub's run and step records, never issue a verdict."""
    repo, source = evidence["repository"], evidence["run"]
    require(type(policy["version"]) is int and policy["version"] == 1 and
            policy["repository"] == repo and policy["plan"] == evidence["plan"] and
            set(policy["commands"]) == original.keys() == jobs.keys(), "unreviewed plan or policy")
    # The commit-to-PR endpoint returns a partial PR without the commit count.
    pr = api(f"pulls/{evidence['pr']}")
    require(positive_integer(pr["number"]) == evidence["pr"] and positive_integer(pr["commits"]) == 1 and
            pr["merge_commit_sha"] == current and pr["merged_at"] and
            pr["base"]["sha"] == evidence["base"] and pr["head"]["sha"] == evidence["head"],
            "changed PR identity or commit count")
    head, tested = evidence["head"], evidence["tested"]
    reviewed_caller(policy["pr"], (evidence["base"], head, tested))
    reviewed_caller(policy["main"], (evidence["base"], current))
    source_run = reviewed_run(policy, "pr", source, head, evidence["revision"], repo)
    reviewed_run(policy, "main", run, current, evidence["revision"], repo)
    confirm_source(source_run, evidence, policy.get("association-recorder"))

    def timestamp(value):
        return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")

    require(timestamp(source_run["updated_at"]) < timestamp(pr["merged_at"]),
            "source completion not proven before merge")
    reasons = {}
    results = {}
    for lane, job in jobs.items():
        results[lane] = ("unknown", "unknown")
        try:
            require(job is not None, "missing or ambiguous push job")
            # Keep real push failures visible even when PR evidence is missing.
            # Never attribute a result to a different run, attempt or commit.
            check_job(job, run, current)
            results[lane] = (job["conclusion"], "unknown")
            seconds = duration(job)
            require(seconds >= 0, "invalid job duration")
            results[lane] = (job["conclusion"], seconds)
            check_job(original[lane], source, head)
            before = fingerprint(original[lane], tested, policy, lane)
            after = fingerprint(job, current, policy, lane)
            require(before == after, "measured inputs differ")
            reasons[lane] = "checkout and measured inputs agree"
        except Unavailable as error:
            reasons[lane] = str(error)
        except (KeyError, TypeError, AttributeError, ValueError):
            reasons[lane] = "missing or malformed job metadata"
    return reasons, results


def observe(env, event, reasons=None):
    repo, current = env["GITHUB_REPOSITORY"], sha(env["GITHUB_SHA"])
    run = int(env["GITHUB_RUN_ID"])
    require(env["GITHUB_RUN_ATTEMPT"] == "1", "rerun")
    recording = env["GITHUB_EVENT_NAME"] == "pull_request"
    if recording:
        pr = event["pull_request"]
        base = sha(pr["base"]["sha"])
        source = run
        tested = current
    else:
        require(env["GITHUB_EVENT_NAME"] == "push" and event["ref"] == "refs/heads/main"
                and event["forced"] is False and event["deleted"] is False and event["after"] == current
                and len(event["commits"]) == 1 and event["commits"][0]["id"] == current,
                "not an ordinary single push")
        base = sha(event["before"])
        pr = one((p for p in pages(f"commits/{current}/pulls")
                  if p["merged_at"] and p["merge_commit_sha"] == current), "ambiguous merge")
    require(pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == repo
            and pr["base"]["ref"] == "main", "fork or different base")
    head = sha(pr["head"]["sha"])
    if not recording:
        source, record = source_record(repo, env["PR_WORKFLOW"], head, env["RECORDER_JOB"])
        match = re.fullmatch(r"ci-observation-v1-([0-9a-f]{40})-([0-9a-f]{64})", record["name"])
        require(match, "unknown record version or format")
        tested = match[1]

    tree = check_commit(api(f"git/commits/{tested}"), [base, head])
    if not recording:
        require(check_commit(api(f"git/commits/{current}"), [base]) == tree, "different tree")
    names = json.loads(env["JOBS"])
    require(set(names) == {"pr", "main"} and names["pr"].keys() == names["main"].keys()
            and all(re.fullmatch("[a-z0-9-]+", key) for key in names["pr"]), "invalid job map")
    original = lanes(source, names["pr"])
    strict = not recording and bool(env.get("POLICY"))
    if not strict:
        require(all(j["conclusion"] == "success" for j in original.values()), "PR lane not green")
    jobs = original if recording else lanes(run, names["main"], partial=strict)
    # A v1 record always describes the source. If its API labels are invalid,
    # only try the policy's reviewed label for reconstructing that digest.
    # fingerprint() still requires actual labels on both jobs for agreement.
    if strict:
        policy = json.loads(env["POLICY"], object_pairs_hook=unique_object)
        if "association-recorder" in policy:
            require(policy["association-recorder"] and policy["association-recorder"] == env["RECORDER_JOB"],
                    "unexpected association recorder")
        require(isinstance(policy["runner"], str) and policy["runner"].strip(), "invalid runner policy")
        labels = {k: record_labels(j, policy["runner"]) for k, j in original.items()}
    else:
        labels = {k: sorted(j["labels"]) for k, j in jobs.items()}
    evidence = dict(version=1, repository=repo, pr=positive_integer(pr["number"]), run=source,
                    attempt=1, tested=tested, base=base, head=head, tree=tree,
                    revision=sha(env["REVISION"]), plan=digest([json.loads(env["PLAN"]), names]),
                    labels=labels)
    name = f"ci-observation-v1-{tested}-{digest(evidence)}"
    if recording:
        return evidence, name, {}
    if not strict:
        require(all(sorted(original[k]["labels"]) == sorted(j["labels"]) for k, j in jobs.items()),
                "different runner labels")
    require(record["name"] == name, "different plan, runner or source identity")
    if strict:
        checked, results = verify(policy, evidence, original, jobs, current, run)
        if reasons is not None:
            reasons.update(checked)
    else:
        results = {key: (job["conclusion"], duration(job)) for key, job in jobs.items()}
    return evidence, "", results


def main():
    env = os.environ
    lines = ["### CI observation", "Full CI required. No reuse authorization."]
    reasons = {}
    try:
        evidence, record, results = observe(env, json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text()), reasons)
        if record:
            (Path(env["RUNNER_TEMP"]) / "ci-observation.json").write_text(json.dumps(evidence))
            with open(env["GITHUB_OUTPUT"], "a") as out:
                print("record=" + record, file=out)
        url = f'{env["GITHUB_SERVER_URL"]}/{env["GITHUB_REPOSITORY"]}/actions/runs/{evidence["run"]}'
        lines.append(f'PR #{evidence["pr"]} [run {evidence["run"]}, attempt 1]({url})')
        lines.append(f'Tested `{evidence["tested"]}` · tree `{evidence["tree"]}`')
        for key, (result, seconds) in results.items():
            comparison = reasons.get(key, "matched metadata")
            lines.append(f"- {key}: {comparison}. Fresh result {result} ({seconds} runner seconds)")
    except Unavailable as error:
        lines.append(f"No comparison — {error}.")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        lines.append("No comparison — unavailable API or malformed input.")
    if env.get("POLICY") and not reasons and env["GITHUB_EVENT_NAME"] == "push":
        lines.append("All lanes require fresh CI. No verified comparison.")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as out:
        print("\n\n".join(lines), file=out)


if __name__ == "__main__":
    main()
