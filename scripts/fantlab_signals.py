"""Derive PocketLib recommendation signals from FantLab classifier weights."""


# IDs come from https://fantlab.ru/bygenre. The input weights are already
# calculated upstream; these cutoffs gate semantic mappings, not sample size.
GENRE_SIGNALS = {
    "1": ("science-fiction", 600),
    "18": ("dystopian", 600),
    "19": ("fantasy", 600),
    "30": ("paranormal", 600),
    "31": ("horror", 600),
    "34": ("mystery", 600),
    "36": ("romance", 650),
    "37": ("historical-fiction", 650),
    "48": ("humor", 550),
    "52": ("adventure", 650),
    "107": ("childrens", 600),
    "225": ("thriller", 650),
}
MOOD_SIGNALS = {
    "22": ("atmospheric", 650),   # The atmosphere of a present-day city is important.
    "23": ("dark", 700),          # Dark fantasy: a bleak atmosphere.
    "31": ("dark", 650),          # Clear horror classification supports p-fear.
    "34": ("mysterious", 650),    # Detective fiction implies a mystery to solve.
    "47": ("reflective", 650),    # Philosophical themes, independent of the form.
    "48": ("funny", 550),
    "52": ("adventurous", 650),
    "225": ("tense", 650),        # Thriller.
    "277": ("informative", 700),  # Popular science or educational content, including fiction.
}


# Each theme describes an explicit classifier choice, including settings
# whose parent and child votes can both support the same reader-facing option.
THEME_TAGS = {
    "fl-contact": ("136",), "fl-quest": ("111",), "fl-growing-up": ("112",),
    "fl-save-world": ("113",), "fl-intrigue": ("68",), "fl-expedition": ("260",),
    "fl-ai": ("137",), "fl-other-world": ("88", "91"),
    "fl-space": ("89", "90", "127"), "fl-future": ("102", "103", "104"),
    "fl-past": ("94", "95", "96", "97", "98", "99"),
}


def _weight(tags, key):
    value = tags.get(key)
    return value if type(value) is int and 0 <= value <= 1000 else 0


def intense_comedy(row):
    tags = row.get("fantlab_tags") or {}
    return (row.get("intense_excluded_humor", False) or _weight(tags, "48") >= 600
            or (_weight(tags, "51") >= 600 and _weight(tags, "50") >= 500)
            or "funny" in (row.get("top_moods") or [])[:3])


def _collect(tags, rules):
    result = {}
    for source, (target, threshold) in rules.items():
        weight = _weight(tags, source)
        if weight >= threshold:
            result[target] = max(result.get(target, 0), weight)
    return result


def _merge_weights(row, tags_key, weights_key, derived):
    tags = row.get(tags_key) or []
    weights = row.get(weights_key) or []
    merged = {tag: weights[index] if index < len(weights) else 0 for index, tag in enumerate(tags)}
    for tag, strength in sorted(derived.items()):
        merged[tag] = max(merged.get(tag, 0), strength)
    row[tags_key] = list(merged)
    row[weights_key] = list(merged.values())


def apply_signals(row):
    """Enrich a feed row in place using its optional ``fantlab_tags`` map."""
    tags = row.get("fantlab_tags")
    if not isinstance(tags, dict):
        return row

    genres = _collect(tags, GENRE_SIGNALS)
    moods = _collect(tags, MOOD_SIGNALS)
    presets = set()

    # A romance or prominent love story is romantic. Prioritize p-love only
    # when the genre and the love storyline corroborate each other.
    romance = genres.get("romance", 0)
    love_story = _weight(tags, "241")
    if romance or love_story >= 700:
        moods["romantic"] = max(romance, love_story if love_story >= 700 else 0)
    if romance and love_story >= 700:
        presets.add("p-love")

    # The site calls 239 lyrical, bright and optimistic. Combine it with
    # explicit humor and reject contradictory dark or black-humor signals.
    optimistic = _weight(tags, "239")
    if optimistic >= 700 and "funny" in moods and "dark" not in moods and _weight(tags, "279") < 600:
        moods["lighthearted"] = min(optimistic, moods["funny"])
        presets.add("p-uplift")

    presets.update(moods)
    for key, identifiers in THEME_TAGS.items():
        if any(_weight(tags, identifier) >= 600 for identifier in identifiers):
            presets.add(key)
    if "historical-fiction" in genres:
        presets.add("p-period")
    if "horror" in genres and ("dark" in moods or "tense" in moods):
        presets.add("p-fear")

    # Splatterpunk explicitly denotes extreme and bloody horror. Adult-only,
    # supernatural monsters, and horror on their own do not establish that.
    splatterpunk = _weight(tags, "233")
    if intense_comedy(row):
        row["intense_excluded_humor"] = True
    if splatterpunk >= 700 and "horror" in genres and not intense_comedy(row):
        votes = (row.get("fantlab_tag_votes") or {}).get("233")
        # Two prior votes temper a unanimous result from a single classifier.
        strength = splatterpunk if votes is None else round(splatterpunk * votes / (votes + 2))
        row["intense_score"] = max(row.get("intense_score") or 0, strength)
        row["intense"] = True
        presets.add("p-intense")

    _merge_weights(row, "genres", "genre_weights", genres)
    _merge_weights(row, "moods", "mood_weights", moods)
    top = list(row.get("top_moods") or [])
    ranked_moods = sorted(moods, key=lambda tag: (-moods[tag], tag))
    top.extend([tag for tag in ranked_moods if tag not in top][:max(0, 3 - len(top))])
    row["top_moods"] = top
    # Historical fiction backs the period preset rather than a genre button.
    row["fantlab_genres"] = sorted(genres.keys() - {"historical-fiction"})
    row["fantlab_presets"] = sorted(presets)
    return row
