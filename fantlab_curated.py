import json
from pathlib import Path


def add_curated(rows):
    curated = json.loads(Path(__file__).with_name("fantlab-curated.json").read_bytes())
    rows = [row for row in rows if row.get("source") != "FantLab"]
    def key(row):
        return row["title"].casefold(), tuple(a.casefold() for a in row["authors"])
    existing = {key(row):row for row in rows}
    for book in curated:
        matched = existing.get(key(book))
        if matched is None:
            rows.append(book)
        else:
            matched["genres"] = list(dict.fromkeys(matched.get("genres", []) + book["genres"]))
            if book.get("intense"):
                matched["intense"] = True
    return rows
