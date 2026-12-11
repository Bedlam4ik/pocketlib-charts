"""Build the PocketLib v1 lookup tables. No reader preferences or menu state."""
import base64
import gzip
import hashlib
import json
import unicodedata

# v1 corresponds to genreMatch and selectedMood in the PocketLib reader.
SUBGENRES = {"sf-science": ["2", "3"], "sf-space": ["4", "6"], "cyberpunk": ["5"], "post-apoc": ["15"], "dark-fantasy": ["23"], "epic-fantasy": ["20"], "urban-fantasy": ["22"], "myth-fantasy": ["29"], "classic-crime": ["186"], "noir": ["187"], "police": ["188"], "gothic": ["227", "228", "229"], "lovecraft": ["232"], "splatter": ["233"], "hard-sf": ["2"], "soft-sf": ["3"], "opera": ["4"], "planetary": ["6"], "steam": ["11"], "diesel": ["12"], "chrono": ["13"], "disaster": ["16"], "utopia": ["17"], "sf-dystopia": ["18"], "heroic": ["21"], "techno": ["211"], "science-f": ["24"], "classic-f": ["26"], "arthur": ["27"], "ghost": ["230"], "occult": ["231"], "zombie": ["234"], "psych-h": ["235"], "timepunk": ["7", "8", "9", "10", "11", "12"], "stonepunk": ["8"], "sandalpunk": ["9"], "clockpunk": ["10"], "pre-tolkien": ["25"], "animal-f": ["28"], "magic-latin": ["161"], "magic-modern": ["162"], "classic-gothic": ["228"], "modern-gothic": ["229"]}
GENRES = set(['science-fiction', 'dystopian', 'fantasy', 'paranormal', 'horror', 'mystery', 'romance', 'humor', 'adventure', 'childrens', 'thriller', 'historical-fiction', 'realism', 'magic-realism', 'tale-parable', 'action', 'surrealism', 'postmodernism', 'psychedelic', 'litrpg', 'western'])
MOODS = set(['funny', 'reflective', 'adventurous', 'romantic', 'informative', 'psychological', 'ironic', 'lyrical', 'parody', 'intricate', 'satirical', 'black-humor'])


def normalize(text):
    text = text.lower().replace("ё", "е")
    return " ".join("".join(c if unicodedata.category(c)[0] in "LN" else " " for c in text).split())


def build(rows, revision):
    names, ids = [], []
    titles, works, groups = {}, {}, {}
    masks = {}
    size = (len(rows) + 7) // 8

    def mark(key):
        if key not in masks:
            masks[key] = bytearray(size)
        return masks[key]

    for key in GENRES | SUBGENRES.keys() | {"fl-" + k for k in MOODS}:
        mark(key)
    for i, b in enumerate(rows):
        ids.append(b["id"])
        title = normalize(b.get("title") or "")
        original = normalize(b.get("original_title") or "")
        names.append(" ".join(filter(None, (title, original, normalize(" ".join(b.get("authors") or []))))))
        native_id = b["id"] - 1_000_000_000
        native = native_id > 0 and b.get("url") == f"https://fantlab.ru/work{native_id}"
        work = native_id if native else b.get("fantlab_work_id")
        if work and work > 0:
            for key in sorted({title, original} - {""}):
                titles.setdefault(key, []).append(i)
            works[work] = i
            path = b.get("fantlab_series_path") or []
            group = path[-1]["id"] if path else b.get("fantlab_series_id")
            if group and group > 0:
                groups.setdefault(group, []).append(i)
        tags = set(b.get("fantlab_genres") or [])
        if native:
            genres = set(b.get("genres") or [])
            tags.update(genres)
            if genres.intersection(("biography", "memoir")):
                tags.add("biography-memoir")
        tags.difference_update(SUBGENRES)
        weights = b.get("subgenre_weights") or {}
        votes = b.get("fantlab_tag_votes") or {}
        for key, classifiers in SUBGENRES.items():
            if any((0 < weights[c] <= 1000 if c in weights else votes.get(c, 0) > 0) for c in classifiers):
                tags.add(key)
        for key in b.get("fantlab_presets") or []:
            if key in MOODS:
                if key != "romantic" or votes.get("241", 0) > 0 or b.get("explicit_love_story"):
                    tags.add("fl-" + key)
            elif key.startswith("fl-") and key[3:] not in MOODS:
                tags.add(key)
        for key in tags:
            mark(key)[i // 8] |= 1 << (i % 8)
    return dict(version=1, revision=revision, ids=ids, names=names, titles=titles, works=works,
                groups=groups, masks={k: base64.b64encode(v).decode() for k, v in sorted(masks.items())})


def publish_lookup(path, rows, revision, blob_id):
    payload = json.dumps(build(rows, revision), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    archive = gzip.compress(payload, mtime=0)
    if len(payload) > 16 << 20 or len(archive) > 5 << 20:
        raise ValueError("Reader lookup exceeds size limit")
    if not path.exists() or path.read_bytes() != archive:
        temp = path.with_suffix(".tmp")
        temp.write_bytes(archive)
        temp.replace(path)
    return dict(version=1, blob=blob_id(archive), size=len(archive), sha256=hashlib.sha256(archive).hexdigest())
