from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import publish_proxy_feed as publication


def part(hour, marker):
    return {"checked_at": f"2024-01-01T{hour:02d}:00:00+00:00", "candidates": [marker]}


def feed(**parts):
    return {"version": 1, "feeds": parts}


class ProxyPublicationTest(unittest.TestCase):
    def test_newer_source_wins_and_remote_wins_ties(self):
        remote = feed(monosans=part(10, "current"), litport=part(11, "tie"),
                      freeharbor=part(8, "old"), other=part(12, "other"))
        local = feed(monosans=part(9, "stale"), litport=part(11, "different"),
                     freeharbor=part(12, "updated"))
        self.assertEqual(publication.merge_feeds(local, remote, datetime(2024, 1, 2, tzinfo=timezone.utc)),
                         feed(monosans=remote["feeds"]["monosans"], litport=remote["feeds"]["litport"],
                              freeharbor=local["feeds"]["freeharbor"], other=remote["feeds"]["other"]))

    def test_unknown_remote_schema_is_not_replaced(self):
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            publication.decode(b'{"version":2,"feeds":{}}', allow_invalid=True)

    def test_fetch_failure_then_concurrent_push_recomputes_merge(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            upstream, worker = root / "origin.git", root / "worker"

            git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

            def run(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, env=git_env,
                                      check=True, capture_output=True, text=True).stdout.strip()

            run(root, "init", "--bare", str(upstream))
            run(root, "init", "-b", "main", "writer")
            writer = root / "writer"
            for key, value in (("user.name", "Test"), ("user.email", "test@example.com")):
                run(writer, "config", key, value)
            run(writer, "remote", "add", "origin", str(upstream))
            file = "proxy-candidates.json"
            (writer / file).write_text(json.dumps(feed(monosans=part(8, "baseline"))), encoding="utf-8")
            run(writer, "add", file)
            run(writer, "commit", "-m", "Baseline")
            run(writer, "push", "origin", "main")
            run(root, "clone", "-b", "main", str(upstream), str(worker))

            original = publication.git
            calls = {"fetch": 0, "push": 0}

            def run_worker(*args, env=None, data=None):
                if args[0] in calls:
                    calls[args[0]] += 1
                if args[0] == "fetch" and calls["fetch"] == 1:
                    raise subprocess.CalledProcessError(1, args)
                if args[0] == "push" and calls["push"] == 1:
                    (writer / file).write_text(json.dumps(feed(monosans=part(12, "remote"))), encoding="utf-8")
                    (writer / "parallel.txt").write_text("other workflow", encoding="utf-8")
                    run(writer, "add", file, "parallel.txt")
                    run(writer, "commit", "-m", "Concurrent refresh")
                    run(writer, "push", "origin", "main")
                return original("-C", str(worker), *args, env={**git_env, **identity, **({"GIT_INDEX_FILE": env["GIT_INDEX_FILE"]} if env else {})},
                                data=data)

            identity = {"GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
                        "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_EMAIL": "test@example.com"}
            local = feed(monosans=part(10, "stale"), litport=part(10, "local"))
            with (patch.object(publication, "git", side_effect=run_worker),
                  patch.object(publication, "sleep")):
                publication.publish(local, "refs/heads/main")
                publication.publish(local, "refs/heads/main")
            self.assertEqual(calls["push"], 2)
            run(worker, "fetch", "origin", "main")
            self.assertEqual(json.loads(run(worker, "show", f"FETCH_HEAD:{file}")),
                             feed(monosans=part(12, "remote"), litport=part(10, "local")))
            self.assertEqual(run(worker, "show", "FETCH_HEAD:parallel.txt"), "other workflow")


if __name__ == "__main__":
    unittest.main()
