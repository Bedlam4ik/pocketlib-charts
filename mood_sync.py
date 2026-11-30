"""Publish a compact manifest and deltas for the weekly mood catalogue."""
import gzip
import hashlib
import json
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def blob_id(data):
    # The reader requests immutable Git blobs by this identifier.
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def publish_mood(rows, directory=Path(".")):
    path = directory / "hardcover-mood.json.gz"
    index = directory / "mood-sync" / "index.json"
    previous = path.read_bytes() if path.exists() else b""
    old = json.loads(gzip.decompress(previous))["books"] if previous else []
    if not rows or len({row["id"] for row in rows}) != len(rows):
        raise ValueError("Empty catalogue or duplicate book IDs")
    unchanged = old == rows
    if unchanged and index.exists():
        return
    full = previous if unchanged else gzip.compress(encode({"version": 1, "books": rows}), mtime=0)
    if len(full) >= 1_000_000:
        raise ValueError("Mood catalogue exceeds GitHub Contents API's base64 limit")
    target = blob_id(full)
    patches = []
    patch = None
    if previous and not unchanged:
        base = blob_id(previous)
        if index.exists():
            last = json.loads(index.read_bytes())
            if last["full"] == base:
                patches = last["patches"][-3:]
        by_id = {row["id"]: row for row in old}
        changes = [row for row in rows if by_id.get(row["id"]) != row]
        order = [row["id"] for row in rows]
        delta = {"changed": changes}
        if order != [row["id"] for row in old]:
            delta["order"] = order
        candidate = gzip.compress(encode(delta), mtime=0)
        if len(candidate) < len(full):
            patch = candidate
            patches.append({"base": base, "target": target, "blob": blob_id(patch), "size": len(patch)})
        else:
            patches = []
    index.parent.mkdir(exist_ok=True)
    if patch is not None:
        # Earlier patch blobs remain reachable through the repository history.
        (index.parent / "latest.gz").write_bytes(patch)
    if not unchanged:
        temp = path.with_suffix(".tmp")
        temp.write_bytes(full)
        temp.replace(path)
    index.write_bytes(encode({"full": target, "size": len(full), "patches": patches}))
