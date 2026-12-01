"""Cycles: collect (hourly snapshot) and run_cycle (rank -> dedupe -> compose -> post -> record)."""

from __future__ import annotations

from datetime import datetime, timezone

import tweepy

from . import fetcher, history, ranker, rephraser, store, trend_scoring
from .config import (
    DEDUP_LOOKBACK_HOURS,
    ENABLE_TREND_SCORING,
    INCLUDE_LINK,
    POST_MIN_INTERVAL_MINUTES,
    RESOLVE_REAL_ARTICLE_URL,
    TOP_N,
    TWEET_MAX_CHARS,
    log,
)
from .models import PostedEntry
from datetime import timedelta


def _fetch_and_rank(now: datetime) -> list | None:
    """Fetch every feed, filter, cluster and rank.

    Ranking also records this cycle's momentum buckets (bot/momentum.py ->
    data/trend_history.json), which is what makes hourly collection useful:
    the 3-hourly post cycle ranks against a time series, not one snapshot.
    Returns None when there is nothing to rank.
    """
    # Fetch all feeds
    try:
        feeds_dict = fetcher.fetch_all_feeds()
    except RuntimeError as exc:
        log.error("All feeds failed to fetch: %s. Skipping this cycle.", exc)
        return None

    # Parse entries from each feed, tagged with feed name
    articles_by_feed: dict[str, list] = {}
    for feed_name, parsed_feed in feeds_dict.items():
        articles = fetcher.parse_entries(parsed_feed, feed_name=feed_name)
        articles_by_feed[feed_name] = articles

    # Merge and deduplicate by link
    all_articles = fetcher.merge_and_dedup_articles({
        feed_name: articles for feed_name, articles in articles_by_feed.items()
    })

    if not all_articles:
        log.warning("No articles returned from feeds this cycle; skipping.")
        return None

    # Apply headline filters
    filtered_articles = []
    filtered_count = 0
    for article in all_articles:
        is_disq, reason = fetcher.is_disqualified(article.title, article.source)
        if is_disq:
            log.debug("Filtered %r: %s", article.title, reason)
            filtered_count += 1
        else:
            filtered_articles.append(article)

    log.info(
        "Filtered %d articles (disqualified). %d articles remain for ranking.",
        filtered_count, len(filtered_articles),
    )

    if not filtered_articles:
        log.warning("All articles were filtered out; nothing to rank.")
        return None

    articles = [a.to_dict() for a in filtered_articles]
    store.save_snapshot(articles)

    ranked = ranker.rank_articles(articles, top_n=TOP_N)
    if not ranked:
        log.warning("Ranking produced no candidates this cycle; skipping.")
        return None

    # Shadow mode: every candidate gets a trend_score on every cycle, whether
    # or not ENABLE_TREND_SCORING is on, so the value that ends up in the
    # analytics log is the score the story *would* have been ranked by. The
    # flag below gates only whether that score is allowed to reorder anything.
    trend_scoring.annotate_trend_scores(ranked)

    if ENABLE_TREND_SCORING:
        ranked = trend_scoring.apply_trend_scoring(ranked)

    # Trend lead: a higher trend-score story may lead over a fresher one.
    ranked = trend_scoring.lead_by_trend(ranked)

    # Log top 5 candidates with momentum breakdown for verification
    for s in ranked[:5]:
        log.info("cand score=%.4f age=%.2fh mom=%.3f trend=%.3f | %s",
                 s.score, s.age_hours,
                 s.score_breakdown.get("momentum", 0.0),
                 s.score_breakdown.get("trend_score", 0.0), s.title[:70])

    return ranked


def collect_cycle() -> None:
    """Hourly snapshot: fetch + rank + record momentum. Never posts.

    Needs no X credentials. Run hourly between the 3-hourly post cycles.
    """
    log.info("=== Collect start ===")
    ranked = _fetch_and_rank(datetime.now(timezone.utc))
    if ranked is not None:
        log.info("Collected snapshot; top story: %s", ranked[0].title[:80])
    log.info("=== Collect complete ===")


def run_cycle(client: tweepy.Client, dry_run: bool = False) -> None:
    log.info("=== Cycle start ===")

    now = datetime.now(timezone.utc)

    # Posting interval gate (skip if less than POST_MIN_INTERVAL_MINUTES since last post)
    if not dry_run:
        posted = history.load_history()
        posted = history.prune_history(posted, now)
        if posted:
            last_post = max(posted, key=lambda e: e.posted_at)
            last_posted_time = datetime.fromisoformat(last_post.posted_at)
            time_since_last = now - last_posted_time
            min_interval = timedelta(minutes=POST_MIN_INTERVAL_MINUTES)
            if time_since_last < min_interval:
                remaining = min_interval - time_since_last
                log.info(
                    "Interval gate: last post was %.1f min ago; "
                    "need %.1f more min before next post. Skipping this cycle.",
                    time_since_last.total_seconds() / 60,
                    remaining.total_seconds() / 60,
                )
                return

    ranked = _fetch_and_rank(now)
    if ranked is None:
        return

    posted = history.prune_history(history.load_history(), now)

    candidate = history.pick_non_duplicate(ranked, posted)
    if candidate is None:
        log.info(
            "All %d top-ranked candidates are duplicates of stories posted in "
            "the last %dh; nothing new to post this cycle.",
            len(ranked), DEDUP_LOOKBACK_HOURS,
        )
        return

    if INCLUDE_LINK and RESOLVE_REAL_ARTICLE_URL:
        resolved_link = fetcher.resolve_article_url(candidate.link)
        if resolved_link != candidate.link:
            log.info("Resolved real article URL: %s", resolved_link)
            candidate.link = resolved_link

    candidate.tweet = rephraser.build_tweet(candidate)

    tweet_length = rephraser.twitter_weighted_length(candidate.tweet)
    if tweet_length > TWEET_MAX_CHARS:
        log.error(
            "Generated tweet exceeds X's char budget as X counts it (%d > %d); "
            "skipping rather than posting malformed content: %r",
            tweet_length, TWEET_MAX_CHARS, candidate.tweet,
        )
        return

    log.info("Selected: %r (score=%s, age=%.2fh)", candidate.title, candidate.score, candidate.age_hours)
    log.info("Tweet (%d chars as X counts it): %s", tweet_length, candidate.tweet)

    if dry_run:
        log.info("[dry-run] Skipping actual post to X.")
        return

    from .poster import post_story  # local import keeps module deps one-way

    tweet_id = post_story(client, candidate.tweet)
    if tweet_id is None:
        log.warning("Post failed; not recording in history so it can be retried.")
        return

    entry = PostedEntry(
        link=candidate.link,
        title=candidate.title,
        posted_at=now.isoformat(),
        tweet_id=tweet_id,
        source=candidate.source,
        score=candidate.score,
        trend_score=candidate.score_breakdown.get("trend_score"),
    )

    posted.append(entry)
    history.save_history(posted)

    # save_history() above writes back a list pruned to DEDUP_LOOKBACK_HOURS,
    # so this entry vanishes from posted_history.json within 48h. Mirror it to
    # the append-only log, which is what later calibration passes read.
    history.append_analytics(
        entry,
        story=candidate,
        rank_position=ranked.index(candidate) + 1 if candidate in ranked else None,
        candidate_count=len(ranked),
    )

    log.info("=== Cycle complete ===")
