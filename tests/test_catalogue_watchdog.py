from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

import catalogue_watchdog as watchdog


def utc(day, hour, minute):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


class CatalogueWatchdogTest(TestCase):
    def test_slot_boundaries(self):
        self.assertEqual(watchdog.scheduled_slot(utc(14, 8, 10)), utc(13, 8, 11))
        self.assertEqual(watchdog.scheduled_slot(utc(14, 8, 10), weekly=True), utc(7, 8, 11))
        self.assertEqual(watchdog.scheduled_slot(utc(15, 8, 10), weekly=True), utc(14, 8, 11))

    def test_grace_then_missing_schedule(self):
        with patch.object(watchdog, "runs", return_value=[]) as runs:
            self.assertFalse(watchdog.check("repo", "daily", False, (), utc(14, 9, 40))[2])
            runs.assert_not_called()
            self.assertTrue(watchdog.check("repo", "daily", False, (), utc(14, 9, 41))[2])

    def test_scheduled_run_and_recovery_each_cover_the_slot(self):
        for event, title in (("schedule", "Daily"), ("workflow_dispatch", "Catalogue watchdog 2026-12-14T08:11:00Z")):
            row = {"id": 7, "event": event, "display_title": title, "status": "completed", "conclusion": "failure"}
            with self.subTest(event=event), patch.object(watchdog, "runs", return_value=[row]) as runs:
                decision = watchdog.check("repo", "daily", False, (), utc(14, 10, 47))
                self.assertFalse(decision[2])
                self.assertIn("run 7 (failure)", decision[1])
                runs.assert_called_once_with("repo", "daily", created=">=2026-12-14T08:11:00Z")

    def test_manual_diagnostics_and_unrelated_push_do_not_cover_slot(self):
        rows = [{"id": 14, "event": "workflow_dispatch", "display_title": "Daily"},
                {"id": 15, "event": "push", "display_title": "Daily"}]
        with patch.object(watchdog, "runs", side_effect=lambda *a, **kw: rows if "created" in kw else []):
            self.assertTrue(watchdog.check("repo", "daily", False, (), utc(14, 10, 47))[2])

    def test_successful_publication_counts_but_diagnostics_do_not(self):
        for event, published in (("push", True), ("workflow_dispatch", True), ("workflow_dispatch", False)):
            row = {"id": 22, "event": event, "display_title": "Daily", "conclusion": "success"}
            with (self.subTest(event=event, published=published),
                  patch.object(watchdog, "runs", side_effect=lambda *a, **kw: [row] if "created" in kw else []),
                  patch.object(watchdog, "published_catalogues", return_value=published) as verify):
                result = watchdog.check("repo", "daily", False, (), utc(14, 10, 47))
                self.assertEqual(result[2], not published)
                verify.assert_called_once_with("repo", 22, False)

    def test_publication_requires_successful_steps(self):
        import json
        steps = [{"name": "Publish Yandex data", "conclusion": "skipped"},
                 {"name": "Publish Hardcover data", "conclusion": "success"}]
        jobs = [{"jobs": [{"steps": steps}]}]
        with patch.object(watchdog.subprocess, "check_output", side_effect=lambda *a, **kw: json.dumps(jobs)):
            self.assertFalse(watchdog.published_catalogues("repo", 1, False))
            self.assertFalse(watchdog.published_catalogues("repo", 1, True))
            steps[0]["conclusion"] = "success"
            self.assertTrue(watchdog.published_catalogues("repo", 1, False))

    def test_weekly_defers_while_shared_collector_is_active(self):
        def runs(repo, workflow, **filters):
            return [{"id": 19}] if workflow == "hardcover-charts.yml" and filters.get("status") == "pending" else []

        with patch.object(watchdog, "runs", side_effect=runs):
            decision = watchdog.check("repo", "hardcover.yml", True, ("hardcover-charts.yml", "pick-menu.yml"), utc(14, 10, 47))
        self.assertFalse(decision[2])
        self.assertIn("run 19", decision[1])

    def test_dispatch_marks_slot_and_second_check_skips(self):
        slot = utc(14, 8, 11)
        recovered = {}
        def dispatch(command, **kwargs):
            workflow = command[3]
            recovered[workflow] = [{"id": 7, "event": "workflow_dispatch", "status": "queued",
                                    "display_title": "Catalogue watchdog " + watchdog.stamp(slot)}]
        def runs(repo, workflow, **filters):
            return recovered.get(workflow, [])

        with (patch.dict("os.environ", {"GITHUB_REPOSITORY": "example/repo"}),
              patch.object(watchdog, "runs", side_effect=runs),
              patch.object(watchdog, "datetime") as clock,
              patch.object(watchdog.subprocess, "run", side_effect=dispatch) as request,
              patch("sys.argv", ["catalogue_watchdog", "--dispatch"])):
            clock.now.return_value = utc(14, 10, 47)
            watchdog.main()
            watchdog.main()
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(call.args[0][-1] == "watchdog_slot=2026-12-14T08:11:00Z"
                            for call in request.call_args_list))

    def test_api_failure_does_not_dispatch(self):
        with (patch.dict("os.environ", {"GITHUB_REPOSITORY": "example/repo"}),
              patch.object(watchdog, "check", side_effect=ValueError("invalid response")),
              patch.object(watchdog.subprocess, "run") as dispatch,
              patch("sys.argv", ["catalogue_watchdog", "--dispatch"])):
            with self.assertRaises(SystemExit):
                watchdog.main()
            dispatch.assert_not_called()
