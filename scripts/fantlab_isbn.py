"""Find a Russian edition by ISBN and take synopsis from its identified work."""
import re

from bs4 import BeautifulSoup

from isbn_sources import collect, fetch, number, title_matches

API = "https://api.fantlab.ru"


def lookup(row, isbn, fields):
    matches = fetch(API + "/search-editions", params={"q": isbn}).json()["matches"]
    for match in matches:
        if isbn not in {number(s) for s in re.split(r"[,;|]", match.get("isbn") or "")}:
            continue
        edition_id = int(match["edition_id"])
        url = f"https://fantlab.ru/edition{edition_id}"
        ed = fetch(f"{API}/edition/{edition_id}/extended").json()
        if ed.get("lang_code") != "ru" or isbn not in {number(s) for s in ed.get("isbns") or []}:
            continue
        if ed.get("edition_type") != "авторская книга" or not title_matches(row["title"], ed["edition_name"]):
            continue
        contents = BeautifulSoup(" ".join(ed.get("content") or []), "html.parser")
        ids = {int(a["href"][5:]) for a in contents.select("a[href]") if re.fullmatch(r"/work\d+", a["href"])
               and title_matches(row["title"], a.get_text(strip=True))}
        if len(ids) != 1:
            continue
        work = fetch(f"{API}/work/{ids.pop()}/extended").json()
        credit = " ".join(a.get(k) or "" for a in work.get("authors") or [] for k in ("name_orig", "name"))
        return collect(row, isbn, url, work["work_name"], credit, work.get("work_description"),
                       ed.get("image"), fields)
    return {"status": "review" if matches else "not_found"}
