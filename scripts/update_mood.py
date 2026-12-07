"""Publish popular Hardcover candidates for the PocketLib genre and mood filters."""
from concurrent.futures import ThreadPoolExecutor
import os
import gzip
import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError

from edition_archive import load_archive, remember, save_archive
from reviewed_editions import rejected
from mood_sync import publish_mood
from update import (
    cached_lookup, retry_deferred_goodreads, restore_goodreads_pause, VERIFIED_LOCAL_TITLES, catalogue_fallback, checked_fantlab_work,
    fantlab_russian_edition, open_library_russian_edition, storygraph_edition,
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
    "nonfiction": {"non-fiction"},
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


def intense_score(tags, genres):
    specific = {"body-horror", "cannibalism", "disgusting"}
    graphic = {"gore", "graphic-violence"}
    evidence = {}
    for rows in tags.values():
        peak = max((row.get("count") or 0 for row in rows), default=0)
        for row in rows:
            slug = UUID_SUFFIX.sub("", row["tagSlug"])
            votes = row.get("count") or 0
            if slug not in specific | graphic or votes < 3 or 2 * votes < peak:
                continue
            # Relative prominence, dampened when only a few readers voted.
            evidence[slug] = max(evidence.get(slug, 0), 100 * votes // (peak + 5))
    if not specific.intersection(evidence) and "horror" not in genres:
        return 0
    return sum(evidence.values())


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
        if not genres and not moods and not previous.get(book["id"], {}).get("fantlab_tags"):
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
        same_title = compact(old.get("title")) == compact(local_title)
        saved_translation = (not local_title and old.get("translation_kind") and old.get("translation_url")
                             and old.get("original_title") == book["title"])
        description = old.get("description") if (same_title or saved_translation) and old.get("description_language") == "ru" else None
        if not description and russian_text(book.get("description")):
            description = book["description"]
        local_cover = cover(edition)
        if compact(old.get("title")) == compact(local_title) and old.get("russian_cover"):
            local_cover = old.get("cover_url") or local_cover
        local_isbns = isbns(edition) if edition else ([correction[1]] if correction else old.get("russian_isbns", []))
        score = intense_score(tags, genres)
        yield {
            "id": book["id"],
            "url": "https://hardcover.app/books/" + book["slug"],
            "title": local_title or book["title"], "original_title": book["title"],
            "authors": book_authors(book), "published": book.get("release_date"),
            "rating": book.get("rating"), "rating_count": book.get("ratings_count"),
            "edition_status": "russian_found" if local_title else "unconfirmed",
            "isbns": isbn_keys(isbns(book.get("default_physical_edition")) + isbns(book.get("default_ebook_edition"))),
            "russian_isbns": local_isbns, "cover_url": local_cover or cover(book), "russian_cover": bool(local_cover),
            "edition_source": "Hardcover" if edition else old.get("edition_source") or old.get("fallback_source"),
            "edition_source_url": old.get("edition_source_url") if old.get("title") == local_title else None,
            **({k:old[k] for k in ("edition_relation","collection_title") if old.get(k)} if same_title and set(local_isbns or []).intersection(old.get("russian_isbns") or []) else {}),
            "description_source_url": old.get("description_source_url") if description and description == old.get("description") else None,
            "cover_source_url": old.get("cover_source_url") if local_cover and old.get("cover_url") == local_cover else None,
            "description_source": old.get("description_source") if description == old.get("description") else "Hardcover" if description else None,
            "description": description,
            "description_language": "ru" if russian_text(description) else None,
            **({k: old[k] for k in ("translation_kind", "translation_url")} if saved_translation else {}),
            "intense": score > 0, "intense_score": score,
            "genres": genres, "moods": moods, "top_moods": top_moods,
            "genre_weights": tag_weights(tags.get("Genre") or [], aliases, "genre", genres),
            "mood_weights": tag_weights(raw_moods, aliases, "mood", moods),
        }


# Bibliographic matches verified against the Russian editions, including collections.
VERIFIED_MOOD_EDITIONS = {
    # https://books.google.com/books?id=OYIUMwEACAAJ
    265529: ("О еде: строго конфиденциально. Записки из кулинарного подполья",
             "9785699482153", "Эксмо", None,
             "Энтони Бурден вспоминает свой путь от первых смен на кухне до работы шеф-поваром и рассказывает, как живут люди по ту сторону ресторанного зала."),
    # https://ast.ru/book/pisma-k-molodomu-poetu-848329/
    435661: ("Письма к молодому поэту", "9785171199203", "АСТ",
             "https://cdn.ast.ru/v2/ASE000000000848329/COVER/cover1__w340.jpg",
             "В письмах начинающему поэту Райнер Мария Рильке размышляет об одиночестве, любви и выборе своего пути в литературе. В это русское издание также вошли «Письма о Сезанне»."),
    # https://fantlab.ru/edition142942 — all four original volumes.
    261377: ("Персеполис", "9785906331014", "Бумкнига",
             "https://fantlab.ru/images/editions/big/142942",
             "Маржан Сатрапи рассказывает в рисунках о своём детстве в Иране во время революции и войны. Это русское издание объединяет все четыре тома, включая историю детства."),
}


def enrich_missing(rows, archive):
    missing = []
    for row in rows:
        verified = VERIFIED_MOOD_EDITIONS.get(row["id"])
        if verified:
            title, isbn, source, artwork, description = verified
            row.update(title=title, russian_isbns=[isbn], edition_source=source, fallback_source=source,
                       edition_status="russian_found", description=description, description_language="ru")
            if artwork:
                row.update(cover_url=artwork, russian_cover=True)
            continue
        if row["edition_status"] == "russian_found":
            continue
        missing.append(row)

    def lookup(row):
        record = archive.setdefault(row["id"], {"id": row["id"]})
        numbers, title, authors = row["isbns"], row["original_title"], row["authors"]
        found = None
        if row["id"] in VERIFIED_LOCAL_TITLES:
            found = catalogue_fallback(row, numbers, authors, record)
        if not found:
            sg = cached_lookup(record, "storygraph", lambda: storygraph_edition(numbers, title, authors, raise_errors=True))
            if sg and not rejected(row["id"], sg[1]):
                found = (*sg, "The StoryGraph", None)
        if not found:
            fl = fantlab_russian_edition(checked_fantlab_work(row, numbers, authors, record))
            if fl:
                found = (fl["title"], fl["isbns"], "Фантлаб", fl["description"])
                if fl.get("url"):
                    record["edition_source_url"] = fl["url"]
                if fl["cover"]:
                    row.update(cover_url=fl["cover"], russian_cover=True)
        if not found:
            ol, _ = cached_lookup(record, "open_library", lambda: open_library_russian_edition(
                numbers, title, authors), lambda result: bool(result[0])) or (None, False)
            if ol:
                found = (ol["title"], ol["isbns"], "Open Library", None)
        if not found:
            found = catalogue_fallback(row, numbers, authors, record)
        if found:
            title, identifiers, source, description = found
            row.update(title=title, russian_isbns=identifiers, edition_status="russian_found", fallback_source=source, edition_source=source)
            if record.get("edition_relation") and record.get("edition_source_url"):
                row["edition_relation"] = record["edition_relation"]
            if record.get("edition_source_url"):
                row["edition_source_url"] = record["edition_source_url"]
            if russian_text(description):
                row.update(description=description, description_language="ru")

    with ThreadPoolExecutor(max_workers=3) as pool:
        for start in range(0, len(missing), 15):
            batch = missing[start:start+15]
            list(pool.map(lookup, batch))
            for row in batch:
                remember(archive, row)
            save_archive(archive)
            print(f"Translation checks: {start+len(batch)}/{len(missing)} saved", flush=True)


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
        "names": ["Non-Fiction", "Non-fiction", "Non Fiction", "Nonfiction", "True Crime", "True crime", "true crime", "Graphic Novel", "Children's"],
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
    archive = load_archive()
    restore_goodreads_pause(archive)
    previous = {}
    for period in ("year", "month"):
        path = Path(f"hardcover-{period}.json")
        if path.exists():
            previous.update((row["id"], row) for row in json.loads(path.read_text(encoding="utf-8"))["books"])
    path = Path("hardcover-mood.json.gz")
    old_rows = {}
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as cached:
            old_rows = {row["id"]: row for row in json.load(cached)["books"]}
    already_archived = set(archive)
    for source in (old_rows, previous):
        for key, row in source.items():
            if key not in already_archived and row.get("source") != "FantLab":
                remember(archive, row)
    rows = list(cards(books, filters, archive))
    if os.getenv("FORCE_MISSING_SINCE"):
        present = {r["id"] for r in rows}
        rows.extend(dict(old) for key,old in old_rows.items() if key not in present and old.get("edition_status") == "unconfirmed")
    from fantlab_curated import add_curated, native_books, seed_confirmed
    native = native_books()
    for book in native:
        if not book.get("hardcover_id"):
            continue
        key = book["hardcover_id"]
        record = archive.setdefault(key, {"id": key})
        work_id = book["source_work_id"]
        if record.get("fantlab_work_id", work_id) == work_id:
            record["fantlab_work_id"] = work_id
            for field in ("fantlab_tags", "fantlab_tag_votes"):
                if field in book:
                    record[field] = book[field]
    seed_confirmed(rows, native)
    enrich_missing(rows, archive)
    retry_deferred_goodreads(rows, archive)
    for row in rows:
        remember(archive, row)
    save_archive(archive)
    from enrich_editions import Store, apply_to_charts, process
    store = Store("data/edition-enrichment")
    with store.writer():
        feed_ids = {row["id"] for row in rows}
        chart_only = [row for key,row in previous.items() if key not in feed_ids]
        process(rows + chart_only, store, archive, workers=8)
        for row in chart_only:
            remember(archive, row)
        for row in rows:
            remember(archive, row)
        save_archive(archive)
        from fantlab_signals import apply_signals
        for row in rows:
            record = archive.get(row["id"], {})
            if record.get("fantlab_work_id"):
                row.update({k: record[k] for k in ("fantlab_work_id", "fantlab_tags", "fantlab_tag_votes") if k in record})
                apply_signals(row)
                row.pop("fantlab_tags", None)
        final = add_curated(rows, native)
        from refresh_review import write_report
        write_report(old_rows, final, archive)
        publish_mood(final)
        apply_to_charts(store)



if __name__ == "__main__":
    main()
