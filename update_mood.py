"""Publish popular Hardcover candidates for the PocketLib genre and mood filters."""
import gzip
import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError

from update import (
    BOOKS, CORRECTED_EDITIONS, book_authors, compact, cover, graphql as hardcover_graphql,
    hardcover_russian_editions, isbn_keys, isbns, russian_text,
)


GENRES = """
adventure art biography business childrens classics comics contemporary cooking
crime drama dystopian fantasy graphic-novel health historical-fiction history
horror humor literary-fiction memoir music mystery nonfiction paranormal
philosophy poetry psychology religion romance science science-fiction self-help
sports thriller travel true-crime war young-adult
""".split()
MOODS = """
adventurous atmospheric challenging cozy dark emotional funny hopeful informative
inspiring lighthearted mysterious reflective relaxing romantic sad tense
""".split()
GENRE_ALIASES = {
    "mystery": {"detective"},
    "childrens": {"children's", "juvenile-fiction"},
    "graphic-novel": {"graphic-novels", "comics-graphic-novels", "comics-&-graphic-novels"},
    "contemporary": {"contemporary-fiction"},
}
UUID_SUFFIX = re.compile(r"-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


def graphql(query, variables=None):
    for attempt in range(4):
        try:
            result = hardcover_graphql(query, variables)
            time.sleep(1)
            return result
        except HTTPError as error:
            if error.code != 429 or attempt == 3:
                raise
            retry_after = error.headers.get("Retry-After", "")
            time.sleep(max(10, min(120, int(retry_after))) if retry_after.isdecimal() else 20 * (attempt + 1))


def tag_aliases():
    filters = {}
    for category, keys in (("genre", GENRES), ("mood", MOODS)):
        for key in keys:
            aliases = {key}
            if category == "genre":
                aliases.update(GENRE_ALIASES.get(key, ()))
            for alias in sorted(aliases):
                filters[category, alias] = key
    return filters


def candidates(filters):
    options = list(filters.items())
    ids = set()
    for offset in range(0, len(options), 4):
        fields, variables, declarations = [], {}, []
        for i, ((category, alias), _) in enumerate(options[offset:offset + 4]):
            name = f"filter{i}"
            variables[name] = {category.title(): [{"tagSlug": alias}]}
            declarations.append(f"${name}: jsonb!")
            limit = 60 if category == "genre" else 40
            fields.append(f"""
              rows{i}: books(where: {{canonical_id: {{_is_null: true}},
                cached_tags: {{_contains: ${name}}}}},
                order_by: [{{users_count: desc}}, {{id: asc}}], limit: {limit}) {{ id }}
            """)
        response = graphql("query(" + ", ".join(declarations) + ") {" + "".join(fields) + "}", variables)
        ids.update(book["id"] for rows in response.values() for book in rows)
    return sorted(ids)


def tag_weights(rows, aliases, category, keys):
    votes = {}
    for row in rows:
        key = aliases.get((category, row["tagSlug"]))
        if key:
            votes[key] = max(votes.get(key, 0), row.get("count") or 0)
    # A single vote on a sparsely tagged book should not imply near certainty.
    total = sum(votes.values()) + 5
    return [round(1000 * votes.get(key, 0) / total) for key in keys]


def cards(books, aliases, previous):
    for book in sorted(books, key=lambda row: (-row["users_count"], row["id"])):
        if not book.get("title") or not book.get("slug"):
            continue
        tags = book.get("cached_tags") or {}
        genres = sorted({aliases["genre", row["tagSlug"]] for row in tags.get("Genre") or []
                         if ("genre", row["tagSlug"]) in aliases})
        raw_moods = sorted(tags.get("Mood") or [], key=lambda row: -row["count"])
        moods = list(dict.fromkeys(aliases["mood", row["tagSlug"]] for row in raw_moods
                                   if ("mood", row["tagSlug"]) in aliases))
        top_moods = list(dict.fromkeys(aliases["mood", row["tagSlug"]] for row in raw_moods[:3]
                                       if ("mood", row["tagSlug"]) in aliases))
        if not genres and not moods:
            continue
        editions = hardcover_russian_editions(book, None)
        edition = next(iter(editions), None)
        def readable_title(title):
            return bool(title and (russian_text(title) or compact(title) == compact(book["title"])
                                   or not any(c.isalpha() for c in title)))
        if edition and not readable_title(edition["title"]):
            edition = next((row for row in editions if readable_title(row["title"])), edition)
        correction = CORRECTED_EDITIONS.get(book["id"])
        if correction:
            edition = next((row for row in hardcover_russian_editions(book, None)
                            if compact(row["title"]) == compact(correction[0])), None)
        old = previous.get(book["id"], {})
        local_title = (edition or {}).get("title")
        if not local_title and correction:
            local_title = correction[0]
        if (not correction and not readable_title(local_title) and old.get("edition_status") == "russian_found"
                and (not local_title or readable_title(old.get("title")))):
            local_title = old.get("title")
            edition = None
        description = old.get("description") if old.get("description_language") == "ru" else None
        if not description and russian_text(book.get("description")):
            description = book["description"]
        local_cover = cover(edition)
        if compact(old.get("title")) == compact(local_title) and old.get("russian_cover"):
            local_cover = old.get("cover_url") or local_cover
        local_isbns = isbns(edition) if edition else ([correction[1]] if correction else old.get("russian_isbns", []))
        yield {
            "id": book["id"],
            "url": "https://hardcover.app/books/" + book["slug"],
            "title": local_title or book["title"], "original_title": book["title"],
            "authors": book_authors(book), "published": book.get("release_date"),
            "rating": book.get("rating"), "rating_count": book.get("ratings_count"),
            "edition_status": "russian_found" if local_title else "unconfirmed",
            "isbns": isbn_keys(isbns(book.get("default_physical_edition")) + isbns(book.get("default_ebook_edition"))),
            "russian_isbns": local_isbns, "cover_url": local_cover or cover(book),
            "description": description,
            "genres": genres, "moods": moods, "top_moods": top_moods,
            "genre_weights": tag_weights(tags.get("Genre") or [], aliases, "genre", genres),
            "mood_weights": tag_weights(raw_moods, aliases, "mood", moods),
        }


def main():
    aliases = tag_aliases()
    tags = graphql('''query($slugs: [String!]!, $names: [String!]!) {
      tag_categories(where: {slug: {_in: ["genre", "mood"]}}) {
        slug
        tags(where: {count: {_gt: 0}}, order_by: {count: desc}, limit: 500) { slug }
      }
      exact: tags(where: {count: {_gt: 0}, tag_category: {slug: {_in: ["genre", "mood"]}},
                 _or: [{slug: {_in: $slugs}}, {tag: {_in: $names}}]}) { slug tag tag_category { slug } }
      languages(where: {language: {_eq: "Russian"}}) { id }
    }''', {
        "slugs": sorted({slug for _, slug in aliases}),
        "names": ["True Crime", "True crime", "true crime", "Graphic Novel", "Children's"],
    })
    filters = {}
    for category in tags["tag_categories"]:
        for row in category["tags"]:
            slug = row["slug"]
            key = aliases.get((category["slug"], UUID_SUFFIX.sub("", slug)))
            if key:
                filters[category["slug"], slug] = key
    for row in tags["exact"]:
        category, slug = row["tag_category"]["slug"], row["slug"]
        key = aliases.get((category, UUID_SUFFIX.sub("", slug))) or aliases.get(
            (category, row["tag"].lower().replace(" ", "-")))
        if key:
            filters[category, slug] = key
    if len(tags["languages"]) != 1 or not filters:
        raise ValueError("Could not resolve Hardcover filters and the Russian language")
    ids = candidates(filters)
    books = []
    query = BOOKS.replace("id slug title", "id slug title cached_tags users_count")
    query = query.replace("limit: 8)", "limit: 48)")
    for offset in range(0, len(ids), 50):
        batch = graphql(query, {"ids": ids[offset:offset + 50], "russian": tags["languages"][0]["id"]})
        books.extend(batch["books"])
    previous = {}
    for period in ("year", "month"):
        path = Path(f"hardcover-{period}.json")
        if path.exists():
            previous.update((row["id"], row) for row in json.loads(path.read_text(encoding="utf-8"))["books"])
    rows = list(cards(books, filters, previous))
    if not rows:
        raise ValueError("Hardcover returned no candidates for the mood catalogue")
    payload = json.dumps({"version": 1, "books": rows}, ensure_ascii=False, separators=(",", ":")).encode()
    compressed = gzip.compress(payload, mtime=0)
    if len(compressed) >= 1_000_000:
        raise ValueError("Mood catalogue exceeds GitHub Contents API's base64 limit")
    path = Path("hardcover-mood.json.gz")
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(compressed)
    temporary.replace(path)


if __name__ == "__main__":
    main()
