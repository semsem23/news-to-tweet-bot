"""Tests for tweet composition."""

from bot.models import RankedStory
from bot.rephraser import (
    compose_expanded_tweet,
    fit_to_budget,
    tighten_text,
    twitter_weighted_length,
)


def make_story(title: str, source: str, cluster_headlines: list, is_breaking: bool = True) -> RankedStory:
    return RankedStory(
        title=title,
        source=source,
        link="https://x",
        published_paris="2026-07-05T14:00:00+02:00",
        cluster_size=len(cluster_headlines),
        cluster_sources=sorted({h["source"] for h in cluster_headlines}),
        cluster_headlines=cluster_headlines,
        is_breaking=is_breaking,
    )


class TestTighten:
    def test_strips_lead_in_and_recapitalizes(self):
        out = tighten_text("According to officials, the city is set to announce new measures in order to reduce traffic")
        assert out == "The city will announce new measures to reduce traffic"

    def test_stylized_brand_casing_preserved(self):
        out = tighten_text("iPhone sales up due to the fact that demand rose")
        assert out.startswith("iPhone")

    def test_clean_headline_unchanged(self):
        title = "Putin visits military installation, vowing to take more of Ukraine"
        assert tighten_text(title) == title


class TestWeightedLength:
    def test_url_counts_as_23_chars(self):
        tweet = "Headline text " + "https://news.google.com/rss/articles/" + "A" * 200
        assert twitter_weighted_length(tweet) == len("Headline text ") + 23

    def test_no_url_counts_normally(self):
        assert twitter_weighted_length("Just plain text.") == len("Just plain text.")


class TestFitToBudget:
    def test_truncates_on_word_boundary_with_ellipsis(self):
        long_text = "word " * 100
        fitted = fit_to_budget(long_text.strip(), 50)
        assert len(fitted) <= 50
        assert fitted.endswith("…")

    def test_short_text_untouched(self):
        assert fit_to_budget("short", 288) == "short"


class TestComposeExpandedTweet:
    def test_multi_source_cluster_expands_with_attribution(self):
        story = make_story(
            "Massive earthquake strikes off Japan coast, tsunami warning issued",
            "Reuters",
            [
                {"title": "Massive earthquake strikes off Japan coast, tsunami warning issued", "source": "Reuters"},
                {"title": "Japan orders coastal evacuations after 7.4 magnitude quake", "source": "BBC"},
            ],
        )
        out = compose_expanded_tweet(story, char_budget=288)
        assert "(Reuters)" in out
        assert "Also reported" in out
        assert "(BBC)" in out
        assert len(out) <= 288

    def test_near_duplicate_alt_wording_skipped(self):
        story = make_story(
            "EU agrees new sanctions package on energy sector",
            "Reuters",
            [
                {"title": "EU agrees new sanctions package on energy sector", "source": "Reuters"},
                {"title": "EU agrees new sanctions package targeting energy sector", "source": "Politico"},
            ],
        )
        out = compose_expanded_tweet(story, char_budget=288)
        assert "Also reported" not in out  # one-word difference adds no info

    def test_single_source_gets_attribution_only(self):
        story = make_story(
            "As Christians are attacked in Israel, government shows little concern",
            "AP",
            [{"title": "As Christians are attacked in Israel, government shows little concern", "source": "AP"}],
        )
        out = compose_expanded_tweet(story, char_budget=288)
        assert out == "As Christians are attacked in Israel, government shows little concern (AP)"

    def test_tight_budget_drops_alt_lines_cleanly(self):
        story = make_story(
            "Massive earthquake strikes off Japan coast, tsunami warning issued",
            "Reuters",
            [
                {"title": "Massive earthquake strikes off Japan coast, tsunami warning issued", "source": "Reuters"},
                {"title": "Japan orders coastal evacuations after 7.4 magnitude quake", "source": "BBC"},
            ],
        )
        out = compose_expanded_tweet(story, char_budget=100)
        assert "Also reported" not in out
        assert len(out) <= 100


class TestClaudeRephrase:
    def _patch(self, monkeypatch, replies):
        import sys, types
        calls = []

        class Block:
            type = "text"
            def __init__(self, t): self.text = t

        class Messages:
            def create(self, **kw):
                calls.append(kw)
                return types.SimpleNamespace(stop_reason="end_turn", content=[Block(replies[min(len(calls) - 1, len(replies) - 1)])])

        class Client:
            def __init__(self, **kw): self.messages = Messages()

        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Client))
        return calls

    def test_fits_first_try(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        calls = self._patch(monkeypatch, ["Short tweet."])
        assert rephrase_with_claude("H", 100, other_headlines=["Alt"]) == "Short tweet."
        assert len(calls) == 1 and "Alt" in calls[0]["messages"][0]["content"]

    def test_retries_once_when_too_long(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        calls = self._patch(monkeypatch, ["x" * 200, "ok"])
        assert rephrase_with_claude("H", 100) == "ok"
        assert len(calls) == 2

    def test_none_when_still_too_long(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        self._patch(monkeypatch, ["x" * 200])
        assert rephrase_with_claude("H", 100) is None

    def test_retries_when_draft_just_copies_headline(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        calls = self._patch(monkeypatch, ["Storm floods Port Alder, leaving 4 dead.", "Four people died as a storm flooded Port Alder."])
        out = rephrase_with_claude("Storm floods Port Alder, leaving 4 dead", 200)
        assert out == "Four people died as a storm flooded Port Alder."
        assert len(calls) == 2
        assert "almost identical" in calls[1]["messages"][0]["content"]

    def test_keeps_copy_if_retry_unavailable_but_valid(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        self._patch(monkeypatch, ["Storm floods Port Alder, leaving 4 dead."])
        assert rephrase_with_claude("Storm floods Port Alder, leaving 4 dead", 200) is not None

    def test_truncated_response_is_discarded(self, monkeypatch):
        import sys, types
        from bot.rephraser import rephrase_with_claude

        class Block:
            type = "text"
            text = "Serbia has decl"

        class Client:
            def __init__(self, **kw):
                self.messages = types.SimpleNamespace(
                    create=lambda **kw: types.SimpleNamespace(stop_reason="max_tokens", content=[Block()])
                )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Client))
        assert rephrase_with_claude("Some headline", 200) is None

    def test_thinking_disabled_and_roomy_max_tokens(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        calls = self._patch(monkeypatch, ["A fresh rewrite of the story."])
        rephrase_with_claude("Some other headline", 200)
        assert calls[0]["thinking"] == {"type": "disabled"}
        assert calls[0]["max_tokens"] >= 400

    def test_retries_when_draft_talks_about_the_headline(self, monkeypatch):
        from bot.rephraser import rephrase_with_claude
        calls = self._patch(monkeypatch, [
            "The death toll has risen to 57. The headline also points to other developments.",
            "The death toll from a strike on a Houthi-run prison has risen to 57.",
        ])
        out = rephrase_with_claude("Death toll from strike on Houthi-run prison climbs to 57, and more Mideast news", 288)
        assert out == "The death toll from a strike on a Houthi-run prison has risen to 57."
        assert "talks about the headline" in calls[1]["messages"][0]["content"]
