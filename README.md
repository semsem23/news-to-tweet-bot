# News-to-Tweet Bot

Fetches [Google News (World edition) RSS](https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en), ranks stories by "trendiness", composes tweet copy, and posts the top story to X/Twitter — **fully autonomous, via GitHub Actions** (no server needed). It **collects news every hour** and **posts every 3 hours**.

## How it works

```
hourly  (collect.yml):  fetch RSS → filter → cluster & rank → record momentum + article snapshots
every 3h (post.yml):    fetch RSS → cluster & rank (uses stored history) → freshness → dedup → compose tweet → post to X
```

Hourly collection builds a time series (how many outlets cover a story, and whether coverage is spiking) that feeds the **momentum** signal, so the 3-hourly post ranks against history rather than a single snapshot.

**Ranking** (no engagement data exists in RSS, so trendiness is approximated):

| Signal | Weight | What it measures |
|---|---|---|
| Feed position | 65% | Position in Google's feed (article #0 scores 1.0; last scores 0.0) |
| Recency | 25% | Exponential decay, 4-hour half-life |
| Source prominence | 5% | Reuters/AP/BBC tier down to unknown outlets |
| Cross-source repetition | 5% | How many outlets covered the same event (headlines clustered by token overlap) |

The composite is multiplied by a gentle **style penalty** (0.92–1.0) that nudges down question/explainer/opinion/live-blog headlines — now that feed position dominates, these refinements break near-ties rather than demoting strong stories. A **freshness constraint** guarantees the posted story is under 2 hours old (progressively widened to 4h/6h/9h if the pull has nothing that fresh).

**Tweet composition** (free, no LLM): the headline is tightened AP-style (filler phrases stripped, wordy constructions contracted), attributed to its source, and — when multiple outlets covered the story — expanded with how other outlets worded it:

> Massive earthquake strikes off Japan coast, tsunami warning issued (Reuters)
>
> Also reported: "Japan orders coastal evacuations after 7.4 magnitude quake" (BBC)

Nothing is ever invented — every character comes from an actual published headline. Optionally, setting `ANTHROPIC_API_KEY` switches to **Claude Haiku** rephrasing into a journalistic style instead (paid, a fraction of a cent per tweet). Haiku sees the main headline plus up to 3 other outlets' headlines and may not add facts; its draft is validated against X's character limit, gets one retry if too long, and falls back to the free composer if it still doesn't fit.

**Safeguards**: 48h duplicate prevention (by link *and* headline similarity, committed back to the repo so it survives ephemeral runners), retry with backoff on rate limits and server errors, no retry on auth failures, char-budget validation using X's real counting rules, and a failed post is never recorded as posted.

## Deploy on GitHub Actions (collect hourly, post every 3 hours)

### 1. Create the X app credentials
In the [X Developer Portal](https://developer.twitter.com/) → your app → **Keys and tokens**:
- Set app permissions to **Read and Write** *first*, then generate/regenerate the **OAuth 1.0a** Access Token & Secret. (Tokens generated before enabling write are read-only forever.)
- You need the OAuth **1.0a** section (Consumer Key/Secret + Access Token/Secret) — *not* the OAuth 2.0 Client ID/Secret.

> Note: X's API is pay-per-use for new developers; posting costs money per tweet. Check current pricing. A post is attempted 8 times a day. A `402 Payment Required` in the logs means the X account has no credits.

### 2. Push this repo to GitHub

```bash
git init
git add .
git commit -m "initial commit"
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

### 3. Add repository secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**, add all four:

| Secret name | Value |
|---|---|
| `X_API_KEY` | OAuth 1.0a Consumer Key |
| `X_API_SECRET` | OAuth 1.0a Consumer Secret |
| `X_ACCESS_TOKEN` | OAuth 1.0a Access Token |
| `X_ACCESS_TOKEN_SECRET` | OAuth 1.0a Access Token Secret |

Optional secrets:

| Secret name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | Enables Haiku rephrasing (free composer is used if unset) |
| `SUPABASE_DB_URL` | Postgres connection string for the Supabase state store (see below) |

### Supabase state store (optional)
When `SUPABASE_DB_URL` is set, the bot keeps its momentum history in Postgres (`momentum_entries`) and saves each collect's articles to `article_snapshots` (pruned after 7 days) instead of committing JSON to the repo. Tables are created on first use with row-level security enabled and no policies, so the public key cannot access them. If the variable is unset or the database is unreachable, the bot falls back to JSON files in `data/`.

GitHub runners have **no IPv6**, so use the **pooler** URL, with the `postgres.<project-ref>` username:

```
postgresql://postgres.<project-ref>:<PASSWORD>@aws-1-<region>.pooler.supabase.com:5432/postgres
```

The direct `db.<ref>.supabase.co` host is IPv6-only and fails from Actions with a connection error.

### 4. Enable and test the workflow
- Repo → **Actions** tab → enable workflows if prompted.
- Select **Collect news (hourly)** → **Run workflow**. The logs should end with `Collect complete` and no `Supabase … falling back` warning.
- Select **Post tweet (every 3 hours)** → **Run workflow** → tick **Dry run** → run. You should see the composed tweet without anything being posted.
- Run again without dry-run to post for real. After that, collect runs hourly on the 16 non-posting hours (UTC) and post runs at 00, 03, …, 21 UTC.
- The two workflows share a concurrency group, so they never run at the same time.

### Things to know about GitHub Actions scheduling
- Cron is **UTC** and **not exact** — runs can be delayed by several minutes under load. The bot's freshness logic is unaffected.
- **Scheduled workflows are disabled automatically after 60 days without repository activity.** The post workflow commits `data/posted_history.json` after each successful post, which counts as activity — but with Supabase enabled the collect runs commit nothing, so if posting is blocked (e.g. X returns 402) or the repo is forgotten for 60 days, re-enable the workflows in the Actions tab.
- The post workflow commits the dedup history back to the repo (`[skip ci]` tagged), which is why it needs `contents: write` permission.

## Run locally instead

```bash
pip install -r requirements.txt
cp .env.example .env       # then fill in your credentials
python main.py --dry-run --once   # test without posting
python main.py --once             # one post cycle (rank, dedup, compose, post)
python main.py --collect          # snapshot only: fetch + rank + record momentum, never posts
python main.py                    # built-in scheduler (runs every 60 min; the 170-min post gate means it posts about every 3h)
```

## Run the tests

```bash
pip install pytest
pytest -v
```

## Project structure

```
├── .github/workflows/
│   ├── collect.yml        # hourly collect (cron + manual trigger)
│   ├── post.yml           # post every 3h (cron + manual trigger w/ dry-run)
│   └── ci.yml             # tests on push/PR
├── bot/
│   ├── config.py          # every tunable in one place
│   ├── models.py          # Article / RankedStory / PostedEntry
│   ├── fetcher.py         # RSS fetch + parse (+ optional link resolution)
│   ├── ranker.py          # clustering, scoring, style penalty, freshness
│   ├── rephraser.py       # tweet composition (free + optional LLM)
│   ├── history.py         # dedup store
│   ├── momentum.py        # cross-source count + spike detection over time
│   ├── store.py           # optional Supabase (Postgres) state store
│   ├── poster.py          # X client + retry-aware posting
│   ├── pipeline.py        # one full cycle
│   └── cli.py             # argparse + local scheduler
├── data/
│   └── posted_history.json  # dedup state (committed by the post workflow)
├── tests/
├── main.py
└── requirements.txt
```

## Configuration

Everything tunable lives in [`bot/config.py`](bot/config.py): feed URL, scoring weights, freshness windows, tweet length (288), whether to include links (off by default), dedup lookback, minimum post interval (170 min), retry policy, source prominence tiers.
