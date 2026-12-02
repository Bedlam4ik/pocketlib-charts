"""Derive PocketLib recommendation signals from FantLab classifier weights."""


# IDs come from https://fantlab.ru/bygenre. The input weights are already
# calculated upstream; these cutoffs gate semantic mappings, not sample size.
PRIMARY_GENRES = {
    "1": "science-fiction",
    "19": "fantasy",
    "31": "horror",
    "34": "mystery",
    "107": "childrens",
}
OTHER_GENRES = {
    "18": ("dystopian", 600),
    "30": ("paranormal", 600),
    "36": ("romance", 650),
    "37": ("historical-fiction", 650),
    "48": ("humor", 550),
    "52": ("adventure", 650),
    "225": ("thriller", 650),
}
MOOD_SIGNALS = {
    "23": ("dark", 700),          # Dark fantasy: a bleak atmosphere.
    "31": ("dark", 650),          # Clear horror classification supports p-fear.
    "34": ("mysterious", 650),    # Detective fiction implies a mystery to solve.
    "47": ("reflective", 650),    # Philosophical themes, independent of the form.
    "48": ("funny", 550),
    "52": ("adventurous", 650),
    "225": ("tense", 650),        # Thriller.
    "241": ("romantic", 700),     # Explicitly prominent romantic subplot.
    "277": ("informative", 700),  # Popular science or educational content, including fiction.
}


def _weight(tags, key):
    value = tags.get(key)
    return value if type(value) is int and 0 <= value <= 1000 else 0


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

    primary = {genre: _weight(tags, source) for source, genre in PRIMARY_GENRES.items()
               if _weight(tags, source) >= 600}
    genres = {**primary, **_collect(tags, OTHER_GENRES)}
    moods = _collect(tags, MOOD_SIGNALS)

    # The site calls 239 lyrical, bright and optimistic. Combine it with
    # explicit humor before treating the result as lighthearted or uplifting.
    if _weight(tags, "239") >= 700 and "funny" in moods and "dark" not in moods:
        moods["lighthearted"] = min(_weight(tags, "239"), moods["funny"])

    presets = set(moods)
    if "historical-fiction" in genres:
        presets.add("p-period")
    if "horror" in primary and ("dark" in moods or "tense" in moods):
        presets.add("p-fear")
    if "lighthearted" in moods:
        presets.add("p-uplift")

    # Splatterpunk explicitly denotes extreme and bloody horror. Adult-only,
    # supernatural monsters, and horror on their own do not establish that.
    splatterpunk = _weight(tags, "233")
    if splatterpunk >= 700 and "horror" in primary:
        row["intense_score"] = max(row.get("intense_score") or 0, splatterpunk)
        row["intense"] = True
        presets.add("p-intense")

    _merge_weights(row, "genres", "genre_weights", genres)
    _merge_weights(row, "moods", "mood_weights", moods)
    top = list(row.get("top_moods") or [])
    ranked_moods = sorted(moods, key=lambda tag: (-moods[tag], tag))
    top.extend([tag for tag in ranked_moods if tag not in top][:max(0, 3 - len(top))])
    row["top_moods"] = top
    row["fantlab_genres"] = sorted(primary)
    row["fantlab_presets"] = sorted(presets)
    return row
