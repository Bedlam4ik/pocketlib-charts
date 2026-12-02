"""Reviewed work/edition pairs. ISBN identifies a publication, including omnibuses."""
import re

# Work ID -> ISBN-13, component title, publication title (when different in scope), evidence.
WELLS = "https://eksmo.ru/book/strategiya-otkhoda-ITD1107832/"
VERIFIED = {
    427560: ("9785041137878", "Нестандартный протокол", "Стратегия отхода", WELLS),
    432448: ("9785041137878", "Стратегия отхода", "Стратегия отхода", WELLS),
    228175: ("9785041019822", "Сюита Апокалипсиса", "Академия Амбрелла. Black Edition",
             "https://eksmo.ru/book/akademiya-ambrella-black-edition-ITD959955/"),
    689711: ("9785041932725", "Неуловимая подача", "", "https://ndc.book24.ru/pim/products/images/9a/7b/01956502-86ea-78b1-930a-5b1077089a7b.pdf"),
}
REJECTED = {448474: "9785437001776", 178957: "9785818907895", 430559: "9785389115859"}


def same_publication(numbers, isbn):
    # Include ISBN-10 only with its proper check digit.
    stem = isbn[3:12]
    check = -sum(int(c) * (10-i) for i,c in enumerate(stem)) % 11
    equivalent = {isbn, stem + ("X" if check == 10 else str(check))}
    return any(re.sub(r"[-\s]", "", n).upper() in equivalent for n in numbers or [])


def rejected(work, numbers):
    return work in REJECTED and same_publication(numbers, REJECTED[work])


def review(row):
    work = row.get("id")
    numbers = row.get("russian_isbns")
    invalid = rejected(work, numbers)
    verified = VERIFIED.get(work)
    if not invalid and not (verified and same_publication(numbers, verified[0])):
        return
    if invalid or row.get("title") != verified[1]:
        for key in ("description", "description_language", "description_source", "description_source_url",
                    "cover_url", "cover_source_url", "russian_edition_id", "fallback_source",
                    "translation_kind", "translation_url", "edition_source_url", "edition_relation", "collection_title"):
            row.pop(key, None)
        row["russian_cover"] = False
    if invalid:
        row.update(title=row["original_title"], russian_isbns=[], edition_status="unconfirmed", edition_source=None)
    else:
        isbn, title, collection, url = verified
        row.update(title=title, russian_isbns=[isbn], edition_status="russian_found", edition_source="Эксмо",
                   edition_source_url=url, edition_relation="contents" if collection else "title")
        if collection:
            row["collection_title"] = collection
