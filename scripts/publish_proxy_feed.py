"""Publish a proxy snapshot without replacing newer lists on the target branch."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import sleep

from update_proxy_feed import OUT, SOURCES, source_age, valid_candidates


def decode(raw, *, allow_invalid=False):
    try:
        feed = json.loads(raw)
    except ValueError:
        feed = None
    if isinstance(feed, dict):
        version = feed.get("version")
        if type(version) is int and version != 1:
            raise ValueError("Unsupported proxy feed version")
        if type(version) is int and isinstance(feed.get("feeds"), dict):
            return feed
    if allow_invalid:
        return {"version": 1, "feeds": {}}
    raise ValueError("Invalid locally generated proxy feed")


def merge_feeds(local, remote, now):
    # Preserve other keys and valid remote sources, even those this collector did not update.
    merged = dict(remote["feeds"])
    for name in SOURCES:
        candidate = local["feeds"].get(name)
        current = merged.get(name)
        candidate_age = source_age(candidate, now)
        current_age = source_age(current, now)
        if (valid_candidates(candidate) and candidate_age is not None and
                (not valid_candidates(current) or current_age is None or candidate_age < current_age)):
            merged[name] = candidate
    return {**remote, "feeds": merged}


def git(*args, env=None, data=None):
    return subprocess.run(["git", *args], env=env, input=data, stdout=subprocess.PIPE, check=True).stdout


def published_snapshot(ref):
    git("fetch", "--no-tags", "origin", ref)
    revision = git("rev-parse", "FETCH_HEAD").decode().strip()
    if not git("ls-tree", revision, "--", OUT.as_posix()):
        return revision, {"version": 1, "feeds": {}}
    return revision, decode(git("show", f"{revision}:{OUT.as_posix()}"), allow_invalid=True)


def publish(local, ref):
    for attempt in range(3):
        try:
            head, remote = published_snapshot(ref)
            now = datetime.now(timezone.utc)
            merged = merge_feeds(local, remote, now)
            if merged == remote:
                if not any(valid_candidates(part) and source_age(part, now) is not None
                           for part in remote["feeds"].values()):
                    raise ValueError("Remote has no valid proxy lists")
                print(f"Remote already has the selected proxy lists at {head}")
                return
            data = (json.dumps(merged, indent=2) + "\n").encode("utf-8")
            with TemporaryDirectory() as folder:
                env = {**os.environ, "GIT_INDEX_FILE": str(Path(folder, "index"))}
                git("read-tree", head, env=env)
                blob = git("hash-object", "-w", "--stdin", data=data).decode().strip()
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{OUT.as_posix()}", env=env)
                tree = git("write-tree", env=env).decode().strip()
                commit = git("commit-tree", tree, "-p", head, "-m", "Update proxy candidates").decode().strip()
            git("push", "origin", f"{commit}:{ref}")
            verified, current = published_snapshot(ref)
            if merge_feeds(merged, current, datetime.now(timezone.utc)) != current:
                raise ValueError("Remote verification found missing or older proxy lists")
            print(f"Verified published proxy lists at {verified}")
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            print(f"Proxy publication attempt {attempt + 1} failed. Fetching the current branch again.")
            sleep(attempt + 1)


if __name__ == "__main__":
    try:
        branch = os.environ["GITHUB_REF_NAME"]
        git("check-ref-format", f"refs/heads/{branch}")
        publish(decode(OUT.read_bytes()), f"refs/heads/{branch}")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Proxy publication failed: {error}") from None
