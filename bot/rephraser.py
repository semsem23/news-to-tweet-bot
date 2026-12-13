"""Tweet composition.

Free path (default): AP-style tightening of the headline + expansion using
real, attributed headlines from other outlets in the same cluster ("Also
reported" lines). Nothing is ever invented — every character comes from an
actual published headline.

Optional paid path: if ANTHROPIC_API_KEY is set, the headline is rewritten
into punchy journalistic copy by the Anthropic API instead.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Optional

from .config import (
    ALT_HEADLINE_MAX_SIMILARITY,
    ANTHROPIC_MODEL,
    INCLUDE_LINK,
    T_CO_LINK_LENGTH,
    TWEET_MAX_CHARS,
)
from .models import RankedStory
from .ranker import jaccard, tokenize

# --------------------------------------------------------------------------
# Length accounting
# --------------------------------------------------------------------------

# X auto-shortens every URL to a fixed 23-char t.co wrapper and counts it
# as such against the character limit — regardless of the URL's real
# length. Length checks on final tweet text must mirror that rule, or long
# Google News redirect URLs (150-300+ raw chars) cause false rejections.
URL_PATTERN = re.compile(r"https?://\S+")
TCO_SHORTENED_LENGTH = 23


def twitter_weighted_length(text: str) -> int:
    """Length of `text` as X would count it: any URL counts as a flat 23
    characters instead of its real length, everything else counts as-is."""
    length = len(text)
    for url in URL_PATTERN.findall(text):
        length += TCO_SHORTENED_LENGTH - len(url)
    return length


def fit_to_budget(tweet: str, char_budget: int) -> str:
    if len(tweet) <= char_budget:
        return tweet
    return tweet[: char_budget - 1].rsplit(" ", 1)[0] + "…"


# --------------------------------------------------------------------------
# Free path: tightening + cluster expansion
# --------------------------------------------------------------------------


def tighten_text(title: str, is_breaking: bool = True) -> str:
    """
    AP-style tightening with no truncation — strips throat-clearing
    lead-ins and contracts wordy constructions into shorter, same-meaning
    synonyms. Deliberately conservative: every substitution is a
    contraction, never a semantic rewrite, so there's no risk of
    distorting facts.
    """
    text = title.strip()

    lead_in_patterns = [
        r"^(Report|Watch|Opinion):\s*",
        r"^According to (reports|officials|sources)[,:]?\s*",
        r"^It (has been reported|is reported) that\s*",
        r"^In a (statement|report)[,:]?\s*",
        r"^Sources say(s)? that\s*",
        r"^Officials (say|said)( that)?\s*",
    ]
    for pattern in lead_in_patterns:
        text = re.sub(pattern, "", text, flags=re.IGNORECASE)

    if not is_breaking:
        text = re.sub(r"^(Breaking:|Just In:)\s*", "", text, flags=re.IGNORECASE)

    contractions = [
        (r"\bin order to\b", "to"),
        (r"\bdue to the fact that\b", "because"),
        (r"\ba number of\b", "several"),
        (r"\bis set to\b", "will"),
        (r"\bare set to\b", "will"),
        (r"\bin the wake of\b", "after"),
        (r"\bwith regard to\b", "on"),
        (r"\bat this point in time\b", "now"),
        (r"\bin light of\b", "given"),
        (r"\bon the grounds that\b", "because"),
        (r"\bfor the purpose of\b", "to"),
        (r"\bin the process of\b", ""),
        (r"\ba total of\b", ""),
    ]
    for pattern, replacement in contractions:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)

    text = re.sub(r"\s{2,}", " ", text).strip()

    # Re-capitalize if stripping/contracting left a lowercase first letter —
    # unless that first word is a stylized-lowercase brand name.
    lowercase_stylized_brands = {"iphone", "ipad", "ipod", "imac", "ios", "ebay", "esports", "eharmony"}
    if text and text[0].islower():
        first_word = text.split(" ", 1)[0].strip(".,!?:;\"'")
        if first_word.lower() not in lowercase_stylized_brands:
            text = text[0].upper() + text[1:]

    return text


def rephrase_rule_based(title: str, char_budget: int, is_breaking: bool = True) -> str:
    """Zero-cost fallback: tighten, then truncate to fit the char budget."""
    text = tighten_text(title, is_breaking)
    if len(text) > char_budget:
        text = text[: char_budget - 1].rsplit(" ", 1)[0] + "…"
    return text


def compose_expanded_tweet(story: RankedStory, char_budget: int) -> str:
    """
    Composes a longer tweet using only real, attributable material: the
    tightened main headline with source attribution, plus how OTHER
    outlets in the same cluster worded the same story ("Also reported"
    lines). Alt headlines are only included when their wording differs
    enough from the main one to actually add information.

    A single-source story can't be expanded this way — it posts as the
    tightened headline plus attribution, however short. Padding it
    further would mean inventing content.
    """
    main = tighten_text(story.title, story.is_breaking)
    body = f"{main} ({story.source})" if story.source and story.source != "Unknown" else main
    if len(body) > char_budget:
        return fit_to_budget(main, char_budget)

    main_tokens = tokenize(story.title)
    seen_sources = {story.source}

    for alt in story.cluster_headlines[1:]:
        alt_title, alt_source = alt["title"], alt["source"]
        if alt_source in seen_sources:
            continue  # one line per outlet is enough
        # Skip near-identical wordings — they'd add length but no info.
        if jaccard(tokenize(alt_title), main_tokens) >= ALT_HEADLINE_MAX_SIMILARITY:
            continue

        line = f"\n\nAlso reported: “{tighten_text(alt_title, story.is_breaking)}” ({alt_source})"
        if len(body) + len(line) > char_budget:
            break
        body += line
        seen_sources.add(alt_source)

    return body


# --------------------------------------------------------------------------
# Optional paid path: Anthropic API
# --------------------------------------------------------------------------

REPHRASE_SYSTEM_PROMPT = """You are a wire-service news editor writing a tweet. Turn the given \
headline into a short, original news post that reads like journalism, not like a copied headline.

How to write it:
- Lead with the single most important fact (who did what), in active voice.
- Add one line of context ONLY if it appears in the headlines provided. Two short sentences \
are ideal when context exists; one sentence otherwise.
- Do NOT copy the headline verbatim or just add a period. Change the sentence structure and \
word choice while keeping every fact exactly.
- Write as a direct news statement. NEVER mention "the headline", "this report", "this article" or
"other outlets". If the headline bundles extra items ("... and more Mideast news", "... and other
stories"), report only the main fact and ignore the roundup tail.
- Neutral, precise tone. No clickbait, no sensational adjectives, no rhetorical questions.
- Never invent details, numbers, names, causes or quotes that are not in the headlines provided.
- Use numerals as given. Keep names spelled exactly as in the source.
- No hashtags unless one obvious topical tag adds real value (max one). No emoji unless it fits \
naturally (usually none).
- Output ONLY the tweet text: no quotes, no preamble, no explanation.
- Hard limit: {char_budget} characters including spaces. Aim for 150-{char_budget} characters \
when there is context to add, shorter otherwise.

Example (invented, for style only; never reuse its facts)
Headline: Storm floods Port Alder, leaving 4 dead and thousands without power
Other outlets: Port Alder declares emergency as river bursts banks; Rescuers search flooded streets in Port Alder
Tweet: Four people have died after a storm flooded Port Alder, cutting power to thousands of homes. The city has declared an emergency as rescuers search the submerged streets."""


_META_PATTERN = re.compile(
    r"\bheadlines?\b|\bthis (report|article|story|piece)\b|\bother outlets\b|\bmore (mideast|world|news)\b",
    re.IGNORECASE,
)


def _has_meta(draft: str) -> bool:
    """True when the draft talks about the source text instead of the news."""
    return bool(_META_PATTERN.search(draft))


def _too_similar(draft: str, title: str) -> bool:
    """True when the draft is essentially the original headline again."""
    from difflib import SequenceMatcher

    def norm(t: str) -> str:
        return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()

    return SequenceMatcher(None, norm(draft), norm(title)).ratio() >= 0.9


def _call_claude(client, system_prompt: str, user_content: str) -> Optional[str]:
    # Haiku 5.5 thinks by default and thinking tokens count against max_tokens,
    # which truncated tweets mid-sentence ("Serbia has decl"). A short rewrite
    # needs no reasoning, so thinking is off (allowed at effort <= high).
    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=600,
        thinking={"type": "disabled"},
        system=system_prompt,
        messages=[{"role": "user", "content": user_content}],
    )
    if response.stop_reason != "end_turn":
        # max_tokens / refusal / anything else: the text may be cut off. Never post it.
        print(f"WARNING: Claude stopped with {response.stop_reason!r}; discarding draft.", file=sys.stderr)
        return None
    text_blocks = [b.text for b in response.content if getattr(b, "type", "") == "text"]
    return "".join(text_blocks).strip().strip('"') or None


def rephrase_with_claude(
    title: str,
    char_budget: int,
    is_breaking: bool = True,
    other_headlines: Optional[list[str]] = None,
) -> Optional[str]:
    """Journalistic rewrite via Haiku. Returns None (caller falls back to the
    free composer) on any failure or if the result can't be made to fit
    `char_budget` as X counts it. One retry is spent on an over-length draft.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None

    try:
        import anthropic
    except ImportError:
        return None

    system_prompt = REPHRASE_SYSTEM_PROMPT.format(char_budget=char_budget)
    if not is_breaking:
        system_prompt += (
            "\n- This report is more than 2 hours old — do NOT use urgency/"
            "immediacy language such as 'breaking', 'just in', 'happening "
            "now', or 'moments ago'."
        )

    user_content = f"Headline: {title}"
    if other_headlines:
        user_content += (
            "\n\nOther outlets (context only — "
            "use facts that appear in these headlines, nothing else):\n"
            + "\n".join(f"- {h}" for h in other_headlines)
        )

    try:
        client = anthropic.Anthropic(api_key=api_key)
        tweet = _call_claude(client, system_prompt, user_content)
        problem = None
        if tweet and twitter_weighted_length(tweet) > char_budget:
            problem = (
                f"Your draft was too long ({twitter_weighted_length(tweet)} chars). "
                f"Rewrite it to at most {char_budget} characters."
            )
        elif tweet and _has_meta(tweet):
            problem = (
                "Your draft talks about the headline/report itself. Rewrite it as a direct "
                "news statement of the main fact only; ignore any 'and more news' roundup tail."
            )
        elif tweet and _too_similar(tweet, title):
            problem = (
                "Your draft is almost identical to the original headline. Rewrite it "
                "with a different sentence structure and word choice, keeping every fact."
            )
        if problem:
            retry = _call_claude(
                client,
                system_prompt,
                user_content + f"\n\nPrevious draft:\n{tweet}\n\n{problem}",
            )
            if retry:
                tweet = retry
        if tweet and twitter_weighted_length(tweet) <= char_budget:
            return tweet
        print("WARNING: Claude draft over budget after retry; falling back to rule-based.", file=sys.stderr)
        return None
    except Exception as exc:  # noqa: BLE001 — degrade, never crash the cycle
        print(f"WARNING: Claude rephrase failed ({exc}); falling back to rule-based.", file=sys.stderr)
        return None


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def build_tweet(story: RankedStory) -> str:
    char_budget = TWEET_MAX_CHARS - (T_CO_LINK_LENGTH if INCLUDE_LINK else 0)

    others = [
        h["title"] for h in story.cluster_headlines[1:4] if h["source"] != story.source
    ]
    tweet_body = rephrase_with_claude(
        story.title, char_budget, is_breaking=story.is_breaking, other_headlines=others
    )
    if tweet_body is None:
        tweet_body = compose_expanded_tweet(story, char_budget)

    tweet_body = fit_to_budget(tweet_body, char_budget)

    if INCLUDE_LINK:
        return f"{tweet_body} {story.link}"
    return tweet_body
