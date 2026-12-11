"""Publish a compact manifest and deltas for the weekly mood catalogue."""
import gzip
from mood_lookup import publish_lookup
import hashlib
import json
import re
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def blob_id(data):
    # The reader requests immutable Git blobs by this identifier.
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def prepare_menu(menu, rows):
    if menu.get("version") != 1:
        raise ValueError("Unknown menu version")
    ids = {b["id"] for b in rows}
    for group in ("genres", "moods", "presets"):
        choices = menu[group]
        keys = [c["key"] for c in choices]
        if len(keys) > 32 or len(keys) != len(set(keys)):
            raise ValueError(f"Invalid {group} keys")
        if group == "genres" and sum(len(k) + 1 for k in keys) > 511:
            raise ValueError("Genre keys exceed the request limit")
        for choice in choices:
            key, label = choice["key"], choice["label"]
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,37}", key) or not label.strip() or len(label.encode()) >= 96 or any(ord(c) < 32 for c in label):
                raise ValueError(f"Invalid menu entry {key}")
            if group == "presets" and not key.startswith("p-"):
                raise ValueError(f"Invalid preset {key}")
            if "rule" in choice:
                rule = choice.pop("rule")
                if group != "presets" or "books" in choice or not (rule.get("all") or rule.get("any")) or not set(rule) <= {"all", "any", "exclude"}:
                    raise ValueError(f"Invalid rule for {key}")
                scored = []
                for row in rows:
                    tags = set(row.get("genres") or []) | set(row.get("moods") or []) | set(row.get("fantlab_presets") or [])
                    if (set(rule.get("all", [])) <= tags and (not rule.get("any") or tags.intersection(rule["any"]))
                            and not tags.intersection(rule.get("exclude", []))):
                        scored.append(row)
                choice["books"] = [r["id"] for r in sorted(scored, key=lambda r: (-int(r.get("rating_count") or 0), r["id"]))[:500]]
            listed = choice.get("books", [])
            if "books" in choice and (group != "presets" or not listed or len(listed) > 500 or len(set(listed)) != len(listed) or not set(listed) <= ids):
                raise ValueError(f"Invalid or empty preset membership: {key}")
    if not any(menu[k] for k in ("genres", "moods", "presets")):
        raise ValueError("Empty menu")
    return menu


def publish_mood(rows, directory=Path(".")):
    path = directory / "hardcover-mood.json.gz"
    index = directory / "mood-sync" / "index.json"
    previous = path.read_bytes() if path.exists() else b""
    old = json.loads(gzip.decompress(previous))["books"] if previous else []
    if not rows or len({row["id"] for row in rows}) != len(rows):
        raise ValueError("Empty catalogue or duplicate book IDs")
    unchanged = old == rows
    menu_path = directory / "mood-menu.json"
    menu = prepare_menu(json.loads(menu_path.read_bytes()), rows) if menu_path.exists() else None
    if unchanged and index.exists():
        last = json.loads(index.read_bytes())
        target = blob_id(previous)
        if last["full"] != target:
            raise ValueError("Catalogue and manifest revisions differ")
        lookup = publish_lookup(index.parent / "lookup.gz", rows, target, blob_id)
        if last.get("lookup") != lookup or (menu is not None and last.get("menu") != menu):
            last["lookup"] = lookup
            if menu is not None:
                last["menu"] = menu
            index.write_bytes(encode(last))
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
    lookup = publish_lookup(index.parent / "lookup.gz", rows, target, blob_id)
    if patch is not None:
        # Earlier patch blobs remain reachable through the repository history.
        (index.parent / "latest.gz").write_bytes(patch)
    if not unchanged:
        temp = path.with_suffix(".tmp")
        temp.write_bytes(full)
        temp.replace(path)
    index.write_bytes(encode({"full": target, "lookup": lookup, "size": len(full), "patches": patches, **({"menu": menu} if menu is not None else {})}))
