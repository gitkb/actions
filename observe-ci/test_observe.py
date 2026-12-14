import json
import unittest
from unittest.mock import patch

import observe


class Observation(unittest.TestCase):
    def setUp(self):
        self.base, self.head, self.tested, self.main, self.tree = [c * 40 for c in "abcde"]
        repo = {"full_name": "example/project"}
        self.pr = dict(number=7, head=dict(repo=repo, sha=self.head),
                       base=dict(repo=repo, sha=self.base, ref="main"),
                       merged_at="2026-01-01", merge_commit_sha=self.main)
        self.event = dict(ref="refs/heads/main", before=self.base, after=self.main,
                          forced=False, deleted=False, commits=[dict(id=self.main)])
        self.env = dict(GITHUB_REPOSITORY=repo["full_name"], GITHUB_SHA=self.tested,
                        GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_NAME="pull_request",
                        GITHUB_RUN_ID="11", REVISION="f"*40, PLAN='{"compiler":"1"}',
                        PR_WORKFLOW="ci.yml", RECORDER_JOB="gate / observe", JOBS=json.dumps({
                            "pr": {"check": "Check", "browser": "Browser"},
                            "main": {"check": "Push check", "browser": "Push browser"}}))
        self.run = dict(head_sha=self.head, event="pull_request", id=11, run_attempt=1,
                        path=".github/workflows/ci.yml", head_repository=repo, conclusion="success")
        self.commits = {
            self.tested: dict(parents=[dict(sha=self.base), dict(sha=self.head)], tree=dict(sha=self.tree)),
            self.main: dict(parents=[dict(sha=self.base)], tree=dict(sha=self.tree)),
        }

        def job(name):
            return dict(name=name, conclusion="success", labels=["ubuntu-24.04"],
                        started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:01:02Z")

        self.jobs = [job("Check"), job("Browser"), job("gate / observe")]
        self.extra_jobs = [dict(name="gate / observe", conclusion=None)]
        self.fresh = [job("Push check"), job("Push browser")]
        self.extra_records = []
        self.records = []
        self.runs = [self.run]
        self.pulls = [self.pr]
        self.mock = patch.object(observe, "api", side_effect=self.api).start()
        self.addCleanup(patch.stopall)
        evidence, name, _ = observe.observe(self.env, dict(pull_request=self.pr))
        self.assertEqual(evidence["tested"], self.tested)
        self.records.append(dict(name=name, expired=False))
        self.env.update(GITHUB_SHA=self.main, GITHUB_EVENT_NAME="push", GITHUB_RUN_ID="12")

    def api(self, path):
        if path.startswith("git/commits/"):
            return self.commits[path.split("/")[-1]]
        if path.startswith("commits/"):
            return self.pulls
        key, batch = {
            "actions/workflows/ci.yml/runs": ("workflow_runs", self.runs),
            "actions/runs/13/artifacts": ("artifacts", self.extra_records),
            "actions/runs/11/artifacts": ("artifacts", self.records),
            "actions/runs/11/attempts/1/jobs": ("jobs", self.jobs),
            "actions/runs/13/attempts/1/jobs": ("jobs", self.extra_jobs),
            "actions/runs/12/attempts/1/jobs": ("jobs", self.fresh),
        }[path.split("?")[0]]
        return {key: batch, "total_count": len(batch)}

    def compare(self):
        return observe.observe(self.env, self.event)

    def test_matched_and_discrepancy_visible(self):
        self.fresh[1]["conclusion"] = "failure"
        evidence, name, results = self.compare()
        self.assertEqual(evidence["run"], 11)
        self.assertFalse(name)
        self.assertEqual(results, {"check": ("success", 62), "browser": ("failure", 62)})

    def test_workflow_path_with_ref(self):
        self.run["path"] = ".github/workflows/ci.yml@refs/heads/main"
        self.assertEqual(self.compare()[0]["run"], 11)
        self.run["path"] = ".github/workflows/other.yml@main"
        with self.assertRaises(observe.Unavailable):
            self.compare()

    @patch("observe.time.sleep")
    def test_recorder_can_finish_after_merge(self, sleep):
        self.run["conclusion"] = None
        sleep.side_effect = lambda _: self.run.update(conclusion="success")
        self.assertEqual(self.compare()[0]["run"], 11)
        sleep.assert_called_once_with(10)

    @patch("observe.time.sleep")
    def test_pending_is_bounded_and_distinct_from_missing(self, sleep):
        self.runs.append(dict(self.run, id=13, conclusion=None))
        with self.assertRaisesRegex(observe.Unavailable, "pending PR observation.*13"):
            self.compare()
        self.assertEqual(sleep.call_count, 2)
        self.runs.clear()
        with self.assertRaisesRegex(observe.Unavailable, "no unique successful PR run"):
            self.compare()
        self.assertEqual(sleep.call_count, 2)

    @patch("observe.time.sleep")
    def test_unrelated_pending_run_does_not_delay_comparison(self, sleep):
        self.runs.append(dict(self.run, id=14, head_sha="0" * 40, conclusion=None))
        self.assertEqual(self.compare()[0]["run"], 11)
        sleep.assert_not_called()

    @patch("observe.time.sleep")
    def test_reruns_neither_delay_nor_compete_with_first_attempt(self, sleep):
        for outcome in [None, "success"]:
            with self.subTest(outcome=outcome):
                rerun = dict(self.run, id=17, run_attempt=2, conclusion=outcome)
                self.runs = [rerun, self.run]
                self.assertEqual(self.compare()[0]["run"], 11)
                self.runs = [rerun]
                with self.assertRaisesRegex(observe.Unavailable, "no unique successful PR run"):
                    self.compare()
        sleep.assert_not_called()

    @patch("observe.time.sleep")
    def test_unrelated_label_with_same_head_has_no_eligible_recorder(self, sleep):
        for outcome in [None, "success"]:
            self.runs = [self.run, dict(self.run, id=13, conclusion=outcome)]
            for jobs in [[dict(name="gate", conclusion="skipped")],
                         [dict(name="gate / observe", conclusion="skipped")]]:
                with self.subTest(outcome=outcome, jobs=jobs):
                    self.extra_jobs = jobs
                    self.assertEqual(self.compare()[0]["run"], 11)
        sleep.assert_not_called()

    @patch("observe.time.sleep")
    def test_jobs_listed_on_later_poll(self, sleep):
        original = self.jobs
        self.jobs = []
        self.run["conclusion"] = None

        def complete(_):
            self.jobs = original
            self.run["conclusion"] = "success"

        sleep.side_effect = complete
        self.assertEqual(self.compare()[0]["run"], 11)
        sleep.assert_called_once_with(10)

    @patch("observe.time.sleep")
    def test_unlisted_run_gets_bounded_grace_without_hiding_actual_record(self, sleep):
        self.extra_jobs = []
        extra = dict(self.run, id=13, conclusion=None)
        self.runs.append(extra)
        self.assertEqual(self.compare()[0]["run"], 11)
        self.assertEqual(sleep.call_count, 2)
        self.runs = [extra]
        with self.assertRaisesRegex(observe.Unavailable, "unlisted.*13"):
            self.compare()
        self.assertEqual(sleep.call_count, 4)
        extra["conclusion"] = "success"
        with self.assertRaisesRegex(observe.Unavailable, "no unique successful PR run"):
            self.compare()
        self.assertEqual(sleep.call_count, 4)

    def test_successful_recorder_without_live_record_is_not_a_candidate(self):
        self.runs.insert(0, dict(self.run, id=13))
        self.extra_jobs = self.jobs
        for records in [[], [dict(name="other", expired=False)],
                        [dict(self.records[0], expired=True)]]:
            with self.subTest(records=records):
                self.extra_records = records
                self.assertEqual(self.compare()[0]["run"], 11)
        self.extra_records = self.records
        with self.assertRaisesRegex(observe.Unavailable, "no unique"):
            self.compare()

    def test_fail_closed(self):
        for obj, key, value in [
            (self.pr["head"], "repo", {"full_name": "outside/fork"}),
            (self.pr, "number", 8), (self.event, "forced", True),
            (self.event, "commits", []), (self.event, "ref", "refs/tags/v1"),
            (self.env, "GITHUB_RUN_ATTEMPT", "2"), (self.run, "run_attempt", 2),
            (self.env, "REVISION", "9"*40), (self.env, "PLAN", "{}"),
            (self.commits[self.main]["tree"], "sha", "9"*40),
            (self.commits[self.tested]["parents"][0], "sha", "9"*40),
            (self.jobs[0], "conclusion", "skipped"), (self.jobs[1], "conclusion", "failure"),
            (self.run, "conclusion", "cancelled"), (self.run, "path", "other.yml"),
            (self.fresh[0], "labels", ["other"]), (self.records[0], "expired", True),
            (self.records[0], "name", self.records[0]["name"].replace("v1", "v2")),
        ]:
            with self.subTest(key=key, value=value), patch.dict(obj, {key: value}):
                with self.assertRaises(observe.Unavailable):
                    self.compare()

    def test_missing_and_ambiguous(self):
        for batch in [self.pulls, self.runs, self.records, self.jobs, self.fresh]:
            original = batch.copy()
            for replacement in [[], original * 2]:
                batch[:] = replacement
                with self.assertRaises(observe.Unavailable):
                    self.compare()
            batch[:] = original

    def test_page_boundaries(self):
        self.mock.side_effect = [{"jobs": list(range(100)), "total_count": 101},
                                 {"jobs": [100], "total_count": 101}]
        self.assertEqual(observe.pages("jobs", "jobs"), list(range(101)))
        self.mock.side_effect = [{"jobs": [], "total_count": 1}]
        with self.assertRaises(observe.Unavailable):
            observe.pages("jobs", "jobs")

    def strict_fixture(self):
        repo = self.pr["head"]["repo"]
        self.pr.update(commits=1, merged_at="2026-01-01T00:10:00Z")
        path = "example/shared/.github/workflows/tests.yml"
        self.run.update(repository=repo, pull_requests=[dict(number=7, base=self.pr["base"], head=self.pr["head"])],
                        status="completed", updated_at="2026-01-01T00:09:59Z",
                        referenced_workflows=[dict(path=path+"@stable", sha=self.env["REVISION"])])
        self.push = dict(self.run, id=12, path=".github/workflows/main.yml",
                         head_sha=self.main, head_branch="main", event="push",
                         status="in_progress", conclusion=None)
        self.policy = dict(version=1, repository=repo["full_name"], runner="ubuntu-24.04",
                           plan=self.compare()[0]["plan"], checkout="Checkout", install="Install",
                           commands=dict(check="Test", browser="Browser"))
        responses = {"pulls/7": self.pr, "actions/runs/11": self.run, "actions/runs/12": self.push}
        for side, run, commits in [("pr", self.run, [self.base, self.head, self.tested]),
                                    ("main", self.push, [self.base, self.main])]:
            self.policy[side] = dict(path=run["path"], blob="1"*40, workflows=[path])
            for ref in commits:
                responses[f"contents/{run['path']}?ref={ref}"] = dict(
                    type="file", path=run["path"], sha="1"*40)
        self.run["path"] += "@refs/pull/7/merge"
        self.responses = responses
        self.mock.side_effect = lambda path: responses[path] if path in responses else self.api(path)
        for jobs, run, checkout in [(self.jobs, self.run, self.tested), (self.fresh, self.push, self.main)]:
            for job, command in zip(jobs, ["Test", "Browser"]):
                names = ["Checkout", "Measure CI inputs", f"CI inputs v1 {checkout} " + "2"*64,
                         "Install", command]
                job.update(run_id=run["id"], run_attempt=1, head_sha=run["head_sha"],
                           status="completed", steps=[
                               dict(name=name, status="completed", conclusion="success", number=i)
                               for i, name in enumerate(names, 1)])

    def strict(self):
        self.env["POLICY"] = json.dumps(self.policy)
        reasons = {}
        observe.observe(self.env, self.event, reasons)
        return reasons

    def test_reviewed_source(self):
        self.strict_fixture()
        self.assertEqual(self.strict(), dict.fromkeys(["browser", "check"],
                                                       "checkout and measured inputs agree"))
        for field in ("head_sha", "run_attempt", "run_id", "status"):
            with patch.dict(self.jobs[0], {field: None}):
                expected = "invalid positive integer" if field in ("run_id", "run_attempt") else "incomplete"
                self.assertIn(expected, self.strict()["check"])

    def test_reviewed_identity_and_policy(self):
        self.strict_fixture()
        for obj, key, value in [
            (self.policy, "version", 2), (self.policy, "plan", "0"*64),
            (self.policy, "commands", {"check": "Test"}), (self.pr, "commits", 2),
            (self.run, "updated_at", "2026-01-01T00:11:00Z"),
            (self.push, "head_sha", self.head), (self.push, "event", "workflow_dispatch"),
            (self.push, "run_attempt", 2), (self.push, "path", "other"),
            (self.push, "referenced_workflows", []),
            (self.run, "referenced_workflows", self.run["referenced_workflows"]*2),
            (self.run["referenced_workflows"][0], "sha", "1"*40),
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                with self.assertRaises(observe.Unavailable):
                    self.strict()
        for key, blob in self.responses.items():
            if key.startswith("contents/"):
                with patch.dict(blob, sha="0"*40), self.assertRaises(observe.Unavailable):
                    self.strict()

    def test_measurements_are_per_job(self):
        self.strict_fixture()
        job = self.fresh[0]
        steps = job["steps"]
        marker = steps[2]
        for obj, key, value in [
            (job, "steps", steps[1:]), (job, "steps", steps + [marker]),
            (marker, "name", "CI inputs v1 " + self.tested + " " + "2"*64),
            (marker, "name", marker["name"][:-1]+"3"), (marker, "number", 7),
            (marker, "name", "CI inputs v2 unknown"), (steps[1], "conclusion", "skipped"),
            (steps[-1], "conclusion", "cancelled"), (job, "conclusion", "failure"),
            (self.policy["commands"], "check", "Other")
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                result = self.strict()
                self.assertNotEqual(result["check"], "checkout and measured inputs agree")
                self.assertEqual(result["browser"], "checkout and measured inputs agree")

    def test_reviewed_qualified_paths_and_nested_refs(self):
        self.strict_fixture()
        self.push["path"] += "@main"
        self.assertIn("agree", self.strict()["check"])
        extra = "other/shared/.github/workflows/nested.yml"
        ref = dict(path=extra+"@v1", sha="9"*40)
        self.push["referenced_workflows"] = [*self.push["referenced_workflows"], ref]
        with self.assertRaises(observe.Unavailable):
            self.strict()
        self.policy["main"]["pinned"] = {extra: ref["sha"]}
        self.assertIn("agree", self.strict()["check"])
        ref["sha"] = "8"*40
        with self.assertRaises(observe.Unavailable):
            self.strict()

    def test_ambiguous_completion_time(self):
        self.strict_fixture()
        self.run["updated_at"] = self.pr["merged_at"]
        with self.assertRaisesRegex(observe.Unavailable, "before merge"):
            self.strict()

    def test_attempt_scoped_jobs_and_incomplete_metadata(self):
        self.strict_fixture()
        del self.jobs[0]["run_attempt"]
        del self.fresh[0]["run_attempt"]
        self.assertIn("agree", self.strict()["check"])
        for obj, key in [(self.jobs[0], "run_id"), (self.fresh[0], "status"),
                         (self.jobs[0], "labels"), (self.jobs[0], "conclusion"),
                         (self.jobs[0]["steps"][1], "number"), (self.fresh[0], "steps"),
                         (self.fresh[0], "completed_at"), (self.fresh[0], "labels")]:
            with self.subTest(key=key):
                old = obj.pop(key)
                result = self.strict()
                obj[key] = old
                self.assertIn("missing", result["check"])
                self.assertIn("agree", result["browser"])

    def test_runner_difference_only_refuses_affected_lane(self):
        self.strict_fixture()
        self.fresh[1]["labels"] = ["different"]
        result = self.strict()
        self.assertIn("agree", result["check"])
        self.assertEqual(result["browser"], "unapproved runner")

    def test_missing_or_duplicate_destination(self):
        self.strict_fixture()
        first, second = self.fresh
        for batch in [[first], [first, second, second]]:
            self.fresh[:] = batch
            self.assertEqual(self.strict(), {"check": "checkout and measured inputs agree",
                                             "browser": "missing or ambiguous push job"})

    def test_pr_association(self):
        self.strict_fixture()
        link, = self.run["pull_requests"]
        for links in [[], [link, link], [dict(link, number=8)], None]:
            with patch.dict(self.run, pull_requests=links), self.assertRaises(observe.Unavailable):
                self.strict()
        bare = self.policy["pr"]["path"]
        for suffix in ["", "@main", "@refs/heads/example", "@pull/7/merge"]:
            with patch.dict(self.run, path=bare+suffix), self.assertRaises(observe.Unavailable):
                self.strict()
        self.run["path"] = bare + "@refs/pull/8/merge"
        with self.assertRaisesRegex(observe.Unavailable, "conflicting source PR ref"):
            self.strict()

    def test_open_pr_measurement_survives_merge(self):
        self.strict_fixture()
        self.policy["association-recorder"] = "gate / observe"
        link, = self.run["pull_requests"]
        self.run["pull_requests"] = []
        check = dict(name="Confirm source PR", number=1, status="completed", conclusion="success")
        marker = dict(number=2, name=f"CI source v1 11 refs/pull/7/merge {self.tested}",
                      status="completed", conclusion="success")
        self.jobs[-1].update(run_id=11, head_sha=self.head, status="completed", steps=[check, marker])
        for suffix in ["", "@main", "@refs/pull/8/merge", "@refs/pull/7/head"]:
            with patch.dict(self.run, path=self.policy["pr"]["path"]+suffix):
                with self.assertRaisesRegex(observe.Unavailable, "source PR ref"):
                    self.strict()
        self.assertIn("agree", self.strict()["check"])
        for obj, key, value in [
            (self.jobs[-1], "steps", []), (self.jobs[-1], "steps", [check, marker, marker]),
            (check, "conclusion", "failure"), (check, "number", 3),
            (check, "number", True), (check, "number", 0), (marker, "number", 1),
            (marker, "number", 2.0), (marker, "number", "2"),
            (self.jobs[-1], "run_id", 12), (marker, "conclusion", "skipped"),
            (marker, "name", marker["name"].replace("pull/7", "pull/8")),
            (self.run, "pull_requests", [dict(link, number=9)])
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                with self.assertRaises(observe.Unavailable):
                    self.strict()

        check["number"], marker["number"] = "10", "2"
        with self.assertRaises(observe.Unavailable):
            self.strict()

    def test_policy_counts_live_records_only(self):
        self.strict_fixture()
        self.runs.insert(0, dict(self.run, id=13))
        self.extra_jobs = self.jobs
        for records in [[], [dict(name="other", expired=False)],
                        [dict(self.records[0], expired=True)]]:
            self.extra_records = records
            self.assertIn("agree", self.strict()["check"])
        self.extra_records = self.records
        with self.assertRaisesRegex(observe.Unavailable, "no unique"):
            self.strict()

    def test_counts_and_attempts_require_positive_json_integers(self):
        self.strict_fixture()
        for bad in [True, False, 1.0, "1", 0, -1, None]:
            for obj, key in [(self.pr, "commits"), (self.run, "run_attempt"),
                             (self.push, "run_attempt")]:
                with self.subTest(key=key, bad=bad), patch.dict(obj, {key: bad}):
                    with self.assertRaises(observe.Unavailable):
                        self.strict()
            for job in [self.jobs[0], self.fresh[0]]:
                with patch.dict(job, run_attempt=bad):
                    result = self.strict()
                    self.assertNotIn("agree", result["check"])
                    self.assertIn("agree", result["browser"])
        self.policy["association-recorder"] = "gate / observe"
        self.jobs[-1].update(run_id=11, head_sha=self.head, status="completed", run_attempt=True)
        with self.assertRaisesRegex(observe.Unavailable, "positive integer"):
            self.strict()

    def test_result_and_summary_require_push_identity(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.strict_fixture()
        self.env["POLICY"] = json.dumps(self.policy)
        job = self.fresh[0]
        for field, bad in [("run_attempt", True), ("run_attempt", 2), ("run_id", 11),
                           ("head_sha", self.head), ("status", "in_progress"), ("conclusion", None)]:
            with self.subTest(field=field), patch.dict(job, {field: bad}):
                reasons = {}
                _, _, results = observe.observe(self.env, self.event, reasons)
                self.assertEqual(results["check"], ("unknown", "unknown"))
                self.assertNotIn("agree", reasons["check"])
                self.assertEqual(results["browser"], ("success", 62))
        with TemporaryDirectory() as tmp, patch.dict(job, run_attempt=True):
            event, summary = Path(tmp, "event"), Path(tmp, "summary")
            event.write_text(json.dumps(self.event))
            with patch.dict(os.environ, dict(self.env, GITHUB_EVENT_PATH=str(event),
                                             GITHUB_STEP_SUMMARY=str(summary), GITHUB_SERVER_URL="https://github.com")):
                observe.main()
            self.assertIn("check: invalid positive integer. Fresh result unknown (unknown runner seconds)",
                          summary.read_text())
        del job["run_attempt"]
        job["conclusion"] = "failure"
        self.assertEqual(self.compare()[2]["check"], ("failure", 62))
        job["started_at"] = None
        self.assertEqual(self.compare()[2]["check"], ("failure", "unknown"))

    def test_job_list_must_identify_every_row(self):
        self.strict_fixture()
        for batch in (self.jobs, self.fresh):
            for extra in [{}, None, {"name": None}, {"name": 1}, {"name": "  "}]:
                batch.append(extra)
                with self.subTest(extra=extra), self.assertRaisesRegex(observe.Unavailable, "incomplete job list"):
                    self.strict()
                batch.pop()

    def test_malformed_source_labels_preserve_other_measurements(self):
        self.strict_fixture()
        for bad in [None, [], [""], ["ubuntu-24.04", None], [True], "ubuntu-24.04"]:
            with self.subTest(labels=bad), patch.dict(self.jobs[0], labels=bad):
                result = self.strict()
                self.assertEqual(result["check"], "unapproved runner")
                self.assertIn("agree", result["browser"])
                name = self.records[0]["name"]
                changed = name[:-1] + ("a" if name[-1] != "a" else "b")
                with patch.dict(self.records[0], name=changed):
                    with self.assertRaisesRegex(observe.Unavailable, "source identity"):
                        self.strict()

    def test_unknown_expiry_cannot_hide_a_second_live_record(self):
        self.strict_fixture()
        self.runs.insert(0, dict(self.run, id=13))
        self.extra_jobs = self.jobs
        for expiry in [{}, {"expired": None}, {"expired": 0}, {"expired": 1}, {"expired": "false"}]:
            self.extra_records = [dict(name="ci-observation-other", **expiry)]
            with self.subTest(expiry=expiry), self.assertRaisesRegex(observe.Unavailable, "unknown observation expiry"):
                self.strict()
        for record in [{}, {"name": None}, {"name": ""}]:
            self.extra_records = [record]
            with self.assertRaisesRegex(observe.Unavailable, "incomplete artifact list"):
                self.strict()

    def test_only_explicit_workflow_pins(self):
        self.strict_fixture()
        path, = self.policy["main"]["workflows"]
        self.policy["main"].update(workflows=[], pinned={path: "7"*40})
        ref = dict(path=path+"@stable", sha="7"*40)
        self.push["referenced_workflows"] = [ref]
        self.assertIn("agree", self.strict()["check"])
        for refs in [[], [ref, ref], [dict(ref, sha="8"*40)], [dict(ref, path=path+"x")]]:
            with patch.dict(self.push, referenced_workflows=refs), self.assertRaises(observe.Unavailable):
                self.strict()
        with patch.dict(self.policy["main"], workflows=[path]), self.assertRaises(observe.Unavailable):
            self.strict()
        self.policy["main"]["pinned"] = {}
        self.push["referenced_workflows"] = []
        self.assertIn("agree", self.strict()["check"])
        for invalid in [None, {}, ""]:
            with patch.dict(self.push, referenced_workflows=invalid), self.assertRaises(observe.Unavailable):
                self.strict()
        with self.assertRaisesRegex(observe.Unavailable, "duplicate policy key"):
            json.loads('{"pinned":{"a":"1","a":"2"}}', object_pairs_hook=observe.unique_object)
