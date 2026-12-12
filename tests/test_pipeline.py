"""Tests for pipeline interval gating and cycle behavior."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from bot.models import PostedEntry
from bot.pipeline import run_cycle


class TestIntervalGate:
    def test_interval_gate_skips_recent_post(self):
        """If last post was inside the interval gate, cycle should skip during non-dry-run."""
        client = MagicMock()
        now_utc = datetime.now(timezone.utc)
        recent_post_time = now_utc - timedelta(minutes=30)

        recent_entry = PostedEntry(
            link="https://example.com/old",
            title="Old story",
            posted_at=recent_post_time.isoformat(),
        )

        with patch("bot.pipeline.history.load_history") as mock_load:
            with patch("bot.pipeline.history.prune_history") as mock_prune:
                with patch("bot.pipeline.fetcher.fetch_all_feeds") as mock_fetch:
                    mock_load.return_value = [recent_entry]
                    mock_prune.return_value = [recent_entry]

                    run_cycle(client, dry_run=False)

                    # fetch_all_feeds should NOT have been called when interval gate blocks
                    mock_fetch.assert_not_called()

    def test_interval_gate_allows_old_post(self):
        """If last post was past the interval gate, cycle should proceed."""
        client = MagicMock()
        now_utc = datetime.now(timezone.utc)
        old_post_time = now_utc - timedelta(minutes=200)

        old_entry = PostedEntry(
            link="https://example.com/old",
            title="Old story",
            posted_at=old_post_time.isoformat(),
        )

        with patch("bot.pipeline.history.load_history") as mock_load:
            with patch("bot.pipeline.history.prune_history") as mock_prune:
                with patch("bot.pipeline.fetcher.fetch_all_feeds") as mock_fetch:
                    with patch("bot.pipeline.fetcher.merge_and_dedup_articles") as mock_merge:
                        with patch("bot.pipeline.log"):
                            mock_load.return_value = [old_entry]
                            mock_prune.return_value = [old_entry]
                            mock_fetch.side_effect = RuntimeError("Test: fetch failed as expected")

                            run_cycle(client, dry_run=False)

                            # fetch_all_feeds SHOULD have been called (fetch error is ok for this test)
                            mock_fetch.assert_called_once()

    def test_dry_run_skips_interval_gate(self):
        """In dry-run mode, interval gate should be skipped."""
        client = MagicMock()
        now_utc = datetime.now(timezone.utc)
        recent_post_time = now_utc - timedelta(minutes=30)

        recent_entry = PostedEntry(
            link="https://example.com/old",
            title="Old story",
            posted_at=recent_post_time.isoformat(),
        )

        with patch("bot.pipeline.history.load_history") as mock_load:
            with patch("bot.pipeline.history.prune_history") as mock_prune:
                with patch("bot.pipeline.fetcher.fetch_all_feeds") as mock_fetch:
                    with patch("bot.pipeline.log"):
                        mock_load.return_value = [recent_entry]
                        mock_prune.return_value = [recent_entry]
                        mock_fetch.side_effect = RuntimeError("Test: fetch failed as expected")

                        run_cycle(client, dry_run=True)

                        # In dry-run, should attempt to fetch (not skip due to interval gate)
                        mock_fetch.assert_called_once()

    def test_empty_history_allows_post(self):
        """If history is empty (first post), cycle should proceed."""
        client = MagicMock()

        with patch("bot.pipeline.history.load_history") as mock_load:
            with patch("bot.pipeline.history.prune_history") as mock_prune:
                with patch("bot.pipeline.fetcher.fetch_all_feeds") as mock_fetch:
                    with patch("bot.pipeline.log"):
                        mock_load.return_value = []
                        mock_prune.return_value = []
                        mock_fetch.side_effect = RuntimeError("Test: fetch failed as expected")

                        run_cycle(client, dry_run=False)

                        # fetch_all_feeds SHOULD be called (no history to gate on)
                        mock_fetch.assert_called_once()


class TestCollect:
    def test_collect_never_posts_or_needs_client(self):
        from bot.pipeline import collect_cycle
        with patch("bot.pipeline.fetcher.fetch_all_feeds", side_effect=RuntimeError("x")):
            collect_cycle()  # no client argument, must not raise


class TestSnapshotFallback:
    ROWS = [{"feed": "WORLD", "title": "Big quake hits coast", "source": "BBC",
             "link": "https://e/1", "published_utc": "2026-12-12T22:00:00+00:00"}]

    def test_post_cycle_ranks_snapshot_when_all_feeds_fail(self):
        from bot import pipeline
        from bot.models import RankedStory
        story = RankedStory(title="Big quake hits coast", source="BBC", link="https://e/1",
                            published_paris="2026-12-12T23:00:00+01:00", cluster_size=1,
                            cluster_headlines=[{"title": "Big quake hits coast", "source": "BBC"}])
        with patch("bot.pipeline.fetcher.fetch_all_feeds", side_effect=RuntimeError("503")), \
             patch("bot.pipeline.store.load_latest_snapshot", return_value=self.ROWS), \
             patch("bot.pipeline.ranker.rank_articles", return_value=[story]) as rank:
            out = pipeline._fetch_and_rank(datetime.now(timezone.utc), snapshot_fallback=True)
        assert out == [story]
        assert rank.call_args[0][0][0]["title"] == "Big quake hits coast"
        assert rank.call_args[0][0][0]["published_paris"].endswith("+01:00")

    def test_collect_does_not_use_fallback(self):
        from bot import pipeline
        with patch("bot.pipeline.fetcher.fetch_all_feeds", side_effect=RuntimeError("503")), \
             patch("bot.pipeline.store.load_latest_snapshot", return_value=self.ROWS) as load:
            assert pipeline._fetch_and_rank(datetime.now(timezone.utc)) is None
        load.assert_not_called()

    def test_no_snapshot_means_skip(self):
        from bot import pipeline
        with patch("bot.pipeline.fetcher.fetch_all_feeds", side_effect=RuntimeError("503")), \
             patch("bot.pipeline.store.load_latest_snapshot", return_value=None):
            assert pipeline._fetch_and_rank(datetime.now(timezone.utc), snapshot_fallback=True) is None
