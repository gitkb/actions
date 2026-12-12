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
        items.extend(batch)
        if len(batch) < 100:
            if field:
                require(len(items) == response["total_count"], "incomplete result")
            return items
    raise Unavailable("pagination limit")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def duration(job):
    def timestamp(key):
        return datetime.datetime.fromisoformat(job[key].replace("Z", "+00:00"))
    return int((timestamp("completed_at") - timestamp("started_at")).total_seconds())


def lanes(run, names):
    jobs = pages(f"actions/runs/{run}/attempts/1/jobs", "jobs")
    require(names and len(set(names.values())) == len(names), "invalid lane map")
    return {key: one((job for job in jobs if job["name"] == name),
                     "missing or ambiguous lane") for key, name in names.items()}


def check_commit(commit, parents):
    require([p["sha"] for p in commit["parents"]] == parents, "different parents")
    return sha(commit["tree"]["sha"])


def recorder_state(run, name):
    jobs = pages(f"actions/runs/{int(run['id'])}/attempts/1/jobs", "jobs")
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
            if (run["run_attempt"] == 1 and run["head_sha"] == head
                    and run["event"] == "pull_request"
                    and run["path"].partition("@")[0] == ".github/workflows/" + workflow
                    and (run.get("head_repository") or {}).get("full_name") == repo
                    and run["conclusion"] in (None, "success")):
                states[recorder_state(run, recorder)].append(int(run["id"]))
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
        candidates.extend((source, a) for a in records
                          if a["name"].startswith("ci-observation-") and not a["expired"])
    if states["unlisted"] and not candidates:
        raise Unavailable(f"PR recorder unlisted after three checks (run {states['unlisted'][0]})")
    return one(candidates, "no unique successful PR run with a live observation")


def observe(env, event):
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
                and not event["forced"] and not event["deleted"] and event["after"] == current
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
    require(all(j["conclusion"] == "success" for j in original.values()), "PR lane not green")
    jobs = original if recording else lanes(run, names["main"])
    evidence = dict(version=1, repository=repo, pr=int(pr["number"]), run=source,
                    attempt=1, tested=tested, base=base, head=head, tree=tree,
                    revision=sha(env["REVISION"]), plan=digest([json.loads(env["PLAN"]), names]),
                    labels={k: sorted(j["labels"]) for k, j in jobs.items()})
    name = f"ci-observation-v1-{tested}-{digest(evidence)}"
    if recording:
        return evidence, name, {}
    require(all(sorted(original[k]["labels"]) == sorted(j["labels"]) for k, j in jobs.items()),
            "different runner labels")
    require(record["name"] == name, "different plan, runner or source identity")
    return evidence, "", {key: (job["conclusion"], duration(job)) for key, job in jobs.items()}


def main():
    env = os.environ
    lines = ["### CI observation", "Full CI required. No reuse authorization."]
    try:
        evidence, record, results = observe(env, json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text()))
        if record:
            (Path(env["RUNNER_TEMP"]) / "ci-observation.json").write_text(json.dumps(evidence))
            with open(env["GITHUB_OUTPUT"], "a") as out:
                print("record=" + record, file=out)
        url = f'{env["GITHUB_SERVER_URL"]}/{env["GITHUB_REPOSITORY"]}/actions/runs/{evidence["run"]}'
        lines.append(f'PR #{evidence["pr"]} [run {evidence["run"]}, attempt 1]({url})')
        lines.append(f'Tested `{evidence["tested"]}` · tree `{evidence["tree"]}`')
        for key, (result, seconds) in results.items():
            lines.append(f"- {key} matched metadata, fresh result {result} ({seconds} runner seconds)")
    except Unavailable as error:
        lines.append(f"No comparison — {error}.")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        lines.append("No comparison — unavailable API or malformed input.")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as out:
        print("\n\n".join(lines), file=out)


if __name__ == "__main__":
    main()
