"""Title helpers shared by metadata display and source searches."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence

from .filename import BRACKET_GROUPS
from .util import normalize_title, sanitize_filename

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_LATIN_RE = re.compile(r"[A-Za-z]")
# any letter outside the Latin blocks
_OTHER_SCRIPT_RE = re.compile(r"[^\W\d_\u0000-\u024f\u1e00-\u1eff]")
_ENGLISH_WORDS = {
    "a",
    "about",
    "after",
    "again",
    "all",
    "and",
    "at",
    "beyond",
    "boy",
    "boys",
    "by",
    "can",
    "day",
    "days",
    "do",
    "does",
    "don't",
    "end",
    "family",
    "for",
    "from",
    "girl",
    "girls",
    "has",
    "have",
    "her",
    "him",
    "his",
    "how",
    "in",
    "is",
    "journey",
    "king",
    "life",
    "love",
    "man",
    "me",
    "miss",
    "mr",
    "my",
    "not",
    "of",
    "on",
    "one",
    "our",
    "queen",
    "s",
    "school",
    "story",
    "that",
    "the",
    "this",
    "to",
    "tomorrow",
    "toy",
    "with",
    "world",
    "you",
    "your",
}
_ROMAJI_HINTS = (
    "-chan",
    "-kun",
    "-sama",
    "-san",
    " chan",
    " kun",
    " sama",
    " san",
)


def split_alt_titles(raw: str | None) -> list[str]:
    return [title.strip() for title in (raw or "").split("\n") if title.strip()]


def source_title_key(title: str) -> str:
    """Use exact text for titles that hold letters of another script.

    The loose normalizer drops those letters, which can leave what another
    series is called: a digit of a Korean alias, or "Another" of
    "フルーツバスケットanother".
    """
    if _OTHER_SCRIPT_RE.search(unicodedata.normalize("NFKC", title)):
        return " ".join(title.casefold().split())
    return normalize_title(title)


def unique_titles(titles: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for title in titles:
        title = title.strip()
        key = source_title_key(title) or title.casefold()
        if not title or key in seen:
            continue
        seen.add(key)
        out.append(title)
    return out


def _query_match_score(candidate: str, query: str | None) -> int:
    nq = normalize_title(query or "")
    nc = normalize_title(candidate)
    if not nq or not nc:
        return 0
    if nc == nq:
        return 100
    if len(nq) >= 5 and (nq in nc or nc in nq):
        return 70
    query_words = set(nq.split())
    cand_words = set(nc.split())
    if query_words and query_words <= cand_words:
        return 50
    return 0


def matched_alias(aliases: list[str], query: str) -> str:
    """Find the alias that explains a search hit, independent of language."""
    best = max(aliases, key=lambda title: _query_match_score(title, query), default="")
    return best if _query_match_score(best, query) >= 50 else ""


def _english_score(title: str) -> int:
    if not _LATIN_RE.search(title) or _CJK_RE.search(title):
        return -20
    letters = [ch for ch in title if ch.isalpha()]
    ascii_letters = [ch for ch in letters if ch.isascii()]
    ascii_ratio = len(ascii_letters) / max(1, len(letters))
    if ascii_ratio < 0.85:
        return -10

    normalized = normalize_title(title)
    words = set(normalized.split())
    score = 0
    score += int(ascii_ratio * 10)
    score += min(18, 3 * len(words & _ENGLISH_WORDS))
    if " " in title:
        score += 2
    if "'" in title or ":" in title:
        score += 3
    lower = title.lower()
    if any(hint in lower for hint in _ROMAJI_HINTS):
        score -= 8
    return score


def english_title(primary: str, alt_titles: list[str], query: str | None = None) -> str:
    """Best effort English display title.

    MangaUpdates often returns the canonical Japanese/romaji title while the
    user's English search lands in associated titles. Prefer the title that
    matched the user's query, then fall back to likely English aliases.
    """

    primary_key = normalize_title(primary) or primary.casefold()
    candidates = [
        title
        for title in unique_titles(alt_titles)
        if (normalize_title(title) or title.casefold()) != primary_key
    ]
    if not candidates:
        return ""

    if query and (match := matched_alias(candidates, query)):
        return match

    scored = sorted(
        ((title, _english_score(title)) for title in candidates),
        key=lambda item: item[1],
        reverse=True,
    )
    if scored and scored[0][1] >= 14:
        return scored[0][0]
    if scored and scored[0][1] >= 12 and len(normalize_title(scored[0][0]).split()) <= 2:
        return scored[0][0]
    return ""


# Editions and spin-offs that sources list under the original's own aliases.
# They have other chapters (or none), so sharing an alias does not make them it.
_EDITION_RE = re.compile(
    r"\b(?:doujinshi|anthology|fan ?colou?red|official colou?red|full colou?red|digital colou?red|"
    r"book ver(?:sion)?|guide ?book|fan ?book|art ?book|novel|pre serialization)\b"
)


def is_other_edition(candidate: str, titles: Iterable[str]) -> bool:
    """Whether a source entry's own title marks it as an edition or spin-off
    that the series' known titles don't mention, e.g. "Tower of God (Book
    Version)" or "Girls' Last Tour Official Anthology Comic"."""
    marks = set(_EDITION_RE.findall(normalize_title(candidate)))
    if not marks:
        return False
    known = {mark for title in titles for mark in _EDITION_RE.findall(normalize_title(title))}
    return not marks <= known


def names_only_series(text: str, series) -> bool:
    """Whether a file or release name is just the series' title, give or take
    bracketed tags: "Nijigahara Holograph (2014) (Digital)". Imports used to
    prefix such names with the title, so "Title - Title (2014)" counts too."""
    name = normalize_title(BRACKET_GROUPS.sub(" ", text))
    prefix = normalize_title(series.title)
    names = {normalize_title(text), name}
    if prefix and name.startswith(f"{prefix} "):
        names.add(name[len(prefix):].strip())
    known = {normalize_title(title) for title in (series.title, *split_alt_titles(series.alt_titles))}
    return bool((names & known) - {""})


def plausible_title_match(candidate: str, query: str) -> bool:
    """Whether a search result's title plausibly IS the queried series, for
    the fallback when no known alt title matched exactly.

    Spacing/punctuation variants ("Kagura Bachi" vs "Kagurabachi") count as
    equal, and so does a title the site cut short ("The Lost Canva..."). A
    longer title is another series, however little it adds: "Berserk of
    Gluttony" is not "Berserk", nor is "Tokyo Ghoul:re" "Tokyo Ghoul"."""
    nc = source_title_key(candidate).replace(" ", "")
    nq = source_title_key(query).replace(" ", "")
    if not nc or len(nq) < 4 or not (nc.isascii() and nq.isascii()):
        return False
    if candidate.rstrip().endswith(("...", "…")):
        return nq.startswith(nc) and len(nc) / len(nq) >= 0.8
    return nc == nq


def title_queries(primary: str, alt_titles: list[str], limit: int = 6) -> list[str]:
    """Search queries ordered by value: canonical title, likely English title,
    then other alternates with English-looking ones first — sources index
    licensed series under their official English name, which isn't always the
    heuristic's top pick (e.g. "You and I Are Polar Opposites" losing to a
    fan-translated "The Polar Opposite You And Me"), so every plausible
    English variant must rank ahead of other-language titles. Raw CJK titles
    are kept; callers that need loose matching can still skip empty
    normalized forms."""

    english = english_title(primary, alt_titles)
    ordered = [primary]
    if english:
        ordered.append(english)
    ordered.extend(sorted(alt_titles, key=_english_score, reverse=True))
    return unique_titles(ordered)[:limit]


def metadata_titles(series) -> list[str]:
    """Known provider names for matching, with a fallback for legacy rows."""
    return unique_titles([
        getattr(series, "provider_title", "") or series.title,
        getattr(series, "title_english", "") or "",
        getattr(series, "title_romaji", "") or "",
        getattr(series, "title_native", "") or "",
        *split_alt_titles(series.alt_titles),
    ])


def metadata_title_queries(series, limit: int = 6) -> list[str]:
    titles = metadata_titles(series)
    return title_queries(titles[0], titles[1:], limit) if titles else []


def closest_match(candidates: Sequence, titles: Sequence[str]):
    """The search result that carries one of the series' titles, or None.
    `titles` go from its main title to lesser aliases, and the result with the
    best of them wins: aliases can include side stories, so a site may list
    "Dr. Stone: 4D Science" ahead of "Dr. Stone"."""
    ranks: dict[str, int] = {}
    for title in titles:
        if key := source_title_key(title):
            ranks.setdefault(key, len(ranks))
    best, best_rank = None, len(ranks)
    for candidate in candidates:
        rank = min((ranks.get(source_title_key(title), best_rank)
                    for title in (candidate.title, *candidate.alt_titles)), default=best_rank)
        if rank < best_rank:
            best, best_rank = candidate, rank
    return best


def alternate_titles(title: str, candidates: list[str]) -> str:
    key = normalize_title(title) or title.casefold()
    return "\n".join(
        candidate for candidate in unique_titles(candidates)
        if (normalize_title(candidate) or candidate.casefold()) != key
    )


def set_display_title(series, title: str) -> bool:
    if title == series.title:
        return False
    if not series.folder_name:
        series.folder_name = sanitize_filename(series.title)
    series.title = title
    series.sort_title = title.lower()
    return True


def find_native_title(alt_titles: list[str]) -> str:
    """Pick the best native title candidate from alternate titles for unlabeled providers.

    Prioritizes kana for Japanese manga, then hangul for Korean manhwa, then
    other CJK ideographs (e.g. Chinese manhua or kanji-only titles).
    """
    candidates = unique_titles(alt_titles)
    for title in candidates:
        if _KANA_RE.search(title):
            return title
    for title in candidates:
        if _HANGUL_RE.search(title):
            return title
    for title in candidates:
        if _CJK_RE.search(title):
            return title
    return ""


def compute_title_variants(
    labeled_titles: dict[str, str] | None,
    canonical: str,
    alt_titles: list[str],
) -> dict[str, str]:
    """Derive english, romaji, and native title variants.

    Labeled providers (AniList) supply explicit language tags. When unlabeled
    (MangaUpdates), romaji is the canonical title if Latin-script and distinct
    from English; native is picked from alternates by script (kana, hangul,
    CJK); and English falls back to a language heuristic.
    """
    labeled = labeled_titles or {}
    english = labeled.get("english", "").strip()
    romaji = labeled.get("romaji", "").strip()
    native = labeled.get("native", "").strip()

    if not english:
        english = english_title(canonical, alt_titles)
        if not labeled and _english_score(canonical) >= max(14, _english_score(english)):
            english = canonical

    if not labeled:
        is_latin = bool(
            _LATIN_RE.search(canonical)
            and not _CJK_RE.search(canonical)
            and not _HANGUL_RE.search(canonical)
        )
        canonical_norm = normalize_title(canonical) or canonical.casefold()
        english_norm = normalize_title(english) or english.casefold()
        if is_latin and canonical_norm != english_norm:
            romaji = canonical
        native = find_native_title(alt_titles)

    return {
        "english": english,
        "romaji": romaji,
        "native": native,
    }


def pick_title(
    preference: str,
    variants: dict[str, str],
    provider_title: str,
) -> str:
    """Select the series title according to user preference.

    Falls back to provider_title if the preferred variant is missing or
    preference is 'provider'.
    """
    if preference == "provider":
        return provider_title
    variant = (variants.get(preference) or "").strip()
    return variant or provider_title


_FOUR_PANEL = re.compile(r"\b(?:4[ -]?(?:koma|panel)|yonkoma|four[ -]panel)\b", re.I)


def incompatible_story(titles: list[str], title: str, description: str) -> bool:
    """A shared creator or alias does not establish that two stories are the same."""
    four_panel = any(_FOUR_PANEL.search(t) for t in titles)
    if _FOUR_PANEL.search(title):
        return not four_panel
    if four_panel and not _FOUR_PANEL.search(description[:250]):
        return True
    # Some associated titles are individual stories collected with a series.
    # If multiple names confirm the same subtitle, reject an unrelated title
    # with a different subtitle, even when it occurs among those aliases.
    if not titles or ":" not in titles[0] or ":" not in title:
        return False
    subtitle = normalize_title(titles[0].split(":", 1)[1])
    if len(subtitle.split()) < 2 or not any(
        subtitle in normalize_title(alias) for alias in titles[1:]
    ):
        return False
    return set(normalize_title(titles[0]).split()).isdisjoint(normalize_title(title).split())


def weak_synopsis_match(title: str, ours: str, theirs: str) -> bool:
    """A single word is a weak identifier. If substantial opening plot
    summaries share no distinctive terms, require an unambiguous title.
    Limit the text to avoid publisher notes and lists of related titles."""
    if len(normalize_title(title).split()) != 1:
        return False

    def words(text: str) -> set[str]:
        return set(re.findall(r"[a-z]{5,}", (text or "")[:300].casefold())) - {
            "their", "there", "about", "after", "which", "these", "those", "where",
            "story", "series", "manga", "other", "would", "first", "while", "world",
        }

    left, right = words(ours), words(theirs)
    if min(len(left), len(right)) < 7 or left & right:
        return False
    # A provider can list several publishers' blurbs in a single field.
    # A verbatim sentence from a later blurb also corroborates the match.
    opening = normalize_title(theirs).split()[:10]
    return " ".join(opening) not in normalize_title(ours)
