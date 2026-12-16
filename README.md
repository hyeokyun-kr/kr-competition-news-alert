# KR Competition News Alert

[한국어](README.ko.md)

E-mail alerts for Korean competition-law news. Every 10 minutes on weekdays, KR Competition News Alert searches Naver News for terms such as 공정위 (KFTC), 담합 (cartel) and 하도급 (subcontracting). For each article it has not seen, an LLM decides whether it is on topic and whether it repeats a story already sent, is a new stage of one (investigation → sanction → appeal), or is new. Only new stories are mailed. Urgent ones, such as an official KFTC action, a court ruling or a scoop, go out at once. Others are batched at fixed times, and columns, regional news and corporate-dealing stories go out once a day in a digest.

- **In use** since 2026-11-07 (trial), and since 2026-11-10 for senior lawyers in the competition practice group of Bae, Kim & Lee (BKL), a Korean law firm. From the trial through 14 December 2026 at 14:08 KST, it judged 100,342 articles and sent 2,117 stories in 198 e-mails (181 alerts and 17 daily digests).
- **Deduplication by an LLM.** One story appears under a different headline at every outlet, so headline matching cannot group them. Each new article is compared with the stories sent in the last 7 days.
- **Links chosen to avoid mail filters.** Mails link only to Naver News (the article page, or a Naver News search for the headline). In tests, Gmail blocked a whole mail because of one particular news-site link, while all 4 test mails with Naver links only went through.
- **Delivery checks.** After sending, it checks the sender's inbox for bounce notices. After the first block of a day it resends without links. After the second it stops until the next working day.
- **Runs on your machine** with a scheduler (launchd on macOS, or cron). State is one SQLite file.
- **Reading desk and phone app.** [KR Competition News Desk](https://github.com/hyeokyun-kr/kr-competition-news-desk) reads the stories this tool collects, marks the ones to act on today, and shows them in a PC dashboard and an Android app.

![Example alert mail, made-up articles](examples/mail_example.png)

## Why

The same story arrives as many articles with different headlines. On 2026-10-29, 24 of 47 articles published in three hours were about one case, all under different titles. On 2026-11-05 one KFTC fine announcement produced 15 articles. A clipping service that lists them all is long, and one that matches headlines still repeats itself.

Links to news sites trip mail filters. Test sends through Gmail on 2026-11-05 and 06:

| Links in the mail | Gmail (sending side) |
| --- | --- |
| None | Delivered |
| News-site article URLs | Whole mail blocked by one particular article link; a batch of 35 small-outlet links was also blocked |
| Naver News article URLs (33 links) | Delivered |
| Naver News search URLs (16 links) | Delivered |

Only 4 test mails carried Naver links alone, so this is a small sample, not a guarantee. On 2026-11-05 the test Gmail account built up 9 blocks and was barred from sending until the evening of 2026-11-06. That is why the tool stops after the second block of a day. On 2026-11-11 an outlet name written as a domain (`example.com`) was read as a link by a spam filter. Outlet names are now written without dots.

## How it works

```mermaid
flowchart LR
  N[(Naver News<br/>search API)] -->|every 10 min,<br/>new articles only| J[LLM judge<br/>criteria/alert_judge.md]
  S[(stories sent<br/>in last 7 days)] --> J
  J -->|drop| X[not sent]
  J -->|same| X
  J -->|new / follow-up| P[pending stories]
  P -->|urgent, or 09:00 · 12:00 · 15:00,<br/>or closing 16:45| A[alert mail]
  P -->|columns, corporate,<br/>regional| D[daily digest 16:45]
  A --> B{bounce notice<br/>in sender inbox?}
  B -->|first block today| R[resend without links]
  B -->|second block| H[stop until next working day]
```

1. **Collect.** Each query is searched newest-first until articles are older than the last check minus 60 minutes. Late-indexed articles are picked up, and articles already judged are skipped. A broad term (불공정, "unfair") counts only when another query term is also in the title or summary.
2. **Judge.** New articles go to the LLM in batches of 40, with the criteria and the list of recent stories (`S12 | time | event | headline`). For each article the LLM returns `new`, `same` (with the story number), `follow_up` (with the story number) or `drop`. It also returns a one-line event, a kind (`news`, `foreign`, `opinion`, `reaction`, `firm`, `corp`, `local`) and `urgent`. Articles of one story in the same batch share a group. A reference to a story that does not exist turns into `new`, so nothing is lost. If the answer is malformed, the batch is asked again. After three failed cycles in a row a desktop notification appears.
3. **Pick one article per story.** The article with a Naver News page is preferred, then the earliest.
4. **Send.** With `send_times`, alerts go after 09:00, 12:00 and 15:00, and everything left goes from 16:45. Urgent stories go at once, together with whatever is waiting. Each alert lists the new stories by section, then the day's earlier stories in grey, so the last mail of the day shows the whole day. The same day's mails form one Outlook conversation (`In-Reply-To`, `References`, `Thread-Index`). Columns, corporate-dealing and regional stories go in one digest after 16:45.
5. **Check links before sending.** For a story without a Naver page, the link is a Naver News search for the headline. Naver cuts long headlines with `...`, and the half-word before it makes the search return nothing, so that word is dropped. If the search still does not find the article, the outlet probably changed the headline. The tool reads the page's `og:title`, if robots.txt allows, and uses it if a search for it finds the same article.
6. **Check delivery.** The tool waits 90 seconds, then searches the sender's inbox over IMAP, read-only, for Gmail rejection notices and Exchange non-delivery reports about this message. Late notices are checked again on the next cycle.
7. **Guard the schedule.** A lock file keeps two cycles from overlapping. Nights, weekends and holidays are skipped, and the first cycle of the next working day picks up the backlog. `finish_by` makes the day's last cycle finish by a fixed time, for machines that are shut down at the end of the day.

## Quick start

Python 3.10 or later.

```bash
git clone https://github.com/hyeokyun-kr/kr-competition-news-alert
cd kr-competition-news-alert
python3 -m venv .venv && .venv/bin/pip install -e ".[test]"

.venv/bin/newsalert demo          # no keys, no network: a made-up day → out/demo/*.html
.venv/bin/python -m pytest        # offline tests
```

`demo` runs a made-up day of 16 articles through the real cycle every 10 minutes. The LLM is replaced by a scripted judge that reads the story numbers from the real prompt. The demo makes 7 alerts and 1 digest.

To run it for real you need:

1. A Naver search API key, from the NAVER API HUB on Naver Cloud (`NAVER_API=hub`, the mode used in production) or from developers.naver.com (`NAVER_API=openapi`).
2. An SMTP account to send from. For Gmail, use an app password. Optionally, IMAP access to the same mailbox for bounce checks.
3. The [Claude Code](https://docs.claude.com/en/docs/claude-code) command-line tool, `claude`. Log it in once, or put `ANTHROPIC_API_KEY` (or `CLAUDE_CODE_OAUTH_TOKEN`) in `.env`; the tool passes these two to `claude` and to nothing else. The judge calls `claude -p` with a JSON schema.

```bash
cp .env.example .env              # fill in keys, sender and recipients
.venv/bin/newsalert check         # shows which keys are set (never their values)
.venv/bin/newsalert dry-run       # one real cycle on a copy of the database; mails saved to out/alert/
.venv/bin/newsalert schedule install    # macOS: launchd, every 10 minutes
```

On macOS, a scheduled job may not be allowed to read a repository kept in Documents, Desktop or on an external disk. Keep it elsewhere, or allow access in System Settings → Privacy & Security.

On Linux, use cron instead. Working hours are checked in Korean time by the tool itself, so cron can call it every 10 minutes on every day. cron's `PATH` is short, so set `CLAUDE_BIN` in `.env` to the full path of `claude`.

```cron
*/10 * * * *  cd /path/to/kr-competition-news-alert && mkdir -p logs && .venv/bin/newsalert run >> logs/cron.log 2>&1
```

## Configuration

Secrets and addresses go in environment variables or `.env`. If both are set, the environment variable wins. See `.env.example`.

| Name | Meaning |
| --- | --- |
| `NAVER_API`, `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET` | Search API mode (`hub` or `openapi`) and key |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USER`, `SMTP_PASSWORD` | Sending account. `SMTP_SECURITY` is `ssl` (465), `starttls` (587) or `none`. With `none`, user and password may be left empty and no login is made |
| `IMAP_HOST`, `IMAP_PORT`, `IMAP_USER`, `IMAP_PASSWORD` | Bounce checks, IMAP over SSL only (993). Leave `IMAP_HOST` empty to turn them off. User and password default to the SMTP ones |
| `ALERT_FROM`, `ALERT_FROM_NAME`, `ALERT_TO`, `ALERT_CC`, `ALERT_BCC` | Sender and recipients, comma-separated. One group address counts as one recipient for the sending provider |
| `CLAUDE_BIN` | Path to `claude` if it is not on `PATH` |
| `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` | Optional. Passed only to the `claude` process |

Everything else is in `config/alert.yaml`, which has comments. The main settings:

| Key | Default | Meaning |
| --- | --- | --- |
| `queries`, `and_queries` | 19 terms; 불공정 | Search terms. Terms in `and_queries` count only together with another term |
| `hours` | Mon–Fri 08:00–17:00, holidays | When cycles run |
| `send_times` | 09:00, 12:00, 15:00 | Batch times for alerts. Remove to fall back to `send_gap_minutes` (30) |
| `closing_minutes` | 15 | From this long before `hours.end`, send everything left |
| `digest_at` | 16:45 | Daily digest of columns, corporate-dealing and regional stories. Remove to keep them in the alerts |
| `finish_by` | 17:15 | All of the day's cycles end by this time |
| `recent_days` | 7 | How far back "already sent" reaches |
| `daily_cap`, `capped_gap_minutes` | 50, 60 | After 50 mails in a day, at most one an hour |
| `judge.prompt`, `judge.model` | `criteria/alert_judge.md`, CLI default | Criteria file and model |

What counts as on topic, the same story, a follow-up, urgent, or digest material is defined in plain Korean in `criteria/alert_judge.md`. To change what gets sent, edit that file, then check the change on a past day:

```bash
.venv/bin/newsalert replay day_articles.json day_events.json --report replay.md
```

`replay` runs a past day through the real LLM every 10 minutes, without sending mail. It compares the result with your own grouping of that day's articles into events and reports three things: events sent more than once, events merged into another and never sent, and events dropped as off-topic. The input format is shown in `examples/replay_*.json`. This command calls the LLM once per batch, which costs money.

## Commands

| Command | What it does |
| --- | --- |
| `newsalert demo` | Made-up day, scripted judge, HTML previews in `out/demo/` |
| `newsalert check` | Lists which keys are set, finds `claude`, reads the config, opens the database |
| `newsalert dry-run` | One cycle now on a copy of the database, ignoring hours. Mails are saved as HTML |
| `newsalert run` | One real cycle. It exits quietly outside working hours. The scheduler calls this |
| `newsalert resume` | Lifts a pause after a block, sending limit or login error. Fix the cause first |
| `newsalert replay A E` | Replays a past day with the real LLM and scores it against a hand grouping |
| `newsalert schedule install\|uninstall\|print\|run-now` | macOS launchd job. `--keep-awake` also keeps the Mac from idle sleep |

Every cycle writes one line to `logs/alert.log`. The database `data/alert.db` keeps every judged article with the LLM's reason, every story, and every mail with its delivery status.

## Verification

All rows except the last three checked the production deployment, from which this repository was extracted. Nobody independent of the author has reviewed any of them. The one-day replay used a reference grouping written by a separate LLM session, not by a lawyer.

| What | Date | Check | By | Result |
| --- | --- | --- | --- | --- |
| Volume | 2026-11-23 16:41 | Rows in the production database | Author | 37,714 articles judged → 811 stories sent in 90 mails (85 alerts, 5 digests) |
| Volume | 2026-12-14 14:08 KST | Production rows checked against stories linked to sent messages | Author | 100,342 articles judged → 2,117 stories in 198 e-mails (181 alerts, 17 digests) |
| Classified as repeats | Same period | `judged.decision = same` | Author | The model marked 8,820 articles as repeats (8.79% of all judgments). |
| Stories per sending day | Same period | Korean dates with at least one dispatch | Author | 2,117 stories over 23 days, averaging 92.0 per day including the partial final day |
| Grouping, one day | 2026-11-07, articles of 2026-11-05 | Replay script, with the criteria and sending rule of that date (each story mailed as soon as found; before the 11-16 digest and the 11-25 fixed times); reference grouping of the 68 articles into 30 events, written from the headlines in a separate Claude Code session | Author's script, LLM-written reference | 68 articles → 25 stories → 20 mails (38 LLM calls). Events merged into another and never sent: 0. Events sent twice: 1 (an event-day article and a party committee's statement, both about platform bills, which the reference had grouped as one). Events dropped: 6, all under "do not send" rules (2 promotional, 1 financial regulator, 1 bid outlook, 2 company results or investment) |
| Repeatability | 2026-11-06 | Same day previewed twice | Author | 2 articles judged differently |
| Link types and mail filters | 2026-11-05 to 06 | Test sends through Gmail | Author | See the table in *Why*. In a preview run over the 2026-11-05 articles before launch, 16 of the 30 stories had no Naver page. A Naver News search for each of those headlines found the article, 16 of 16 |
| Truncated headlines | 2026-11-18 | That day's 13 headlines cut with `...`, searched on Naver by hand | Author | Article found: 9 of 13 before the fix, 13 of 13 after |
| Renamed headlines | 2026-11-25 | Check run over the 262 stories sent without a Naver page from 11-18 to 11-25 (84 s) | Author's script, results checked by author | 4 headlines replaced, all 4 really renamed by the outlet, 0 wrong |
| What was being sent | 2026-11-16 | 458 stories sent on 11-07, 11-13 and 11-16, classified by headline | Author | About 60 (13%) were core new facts: KFTC, court, prosecution or National Assembly action, or scoops. Columns 80, corporate news about 88, regional 10. Columns, regional news and the corporate internal-dealing stories (about 20) moved to the digest. Company results, M&A and other corporate news without a competition angle are no longer sent |
| Mails per day | 2026-11-25 | Real stories of 11-17 to 11-25 re-simulated under each sending rule | Author's script | Every 30 min: 14–16 a day. Fixed times with urgent at once: 4–9 a day (about 6). Adopted on 2026-11-25 |
| Urgent rule rewording | 2026-11-25 | 276 news and foreign stories re-judged by headline with the old and new criteria | Author's script | Urgent: 23 → 27 (4 false → true, 0 true → false). Mails per day 4–9 under both |
| This repository: tests | 2026-11-30 | `pytest`, offline. Fake Naver, fake LLM (scripted, and a fake `claude` executable), fake SMTP and IMAP | Author | 181 pass, including a full day of `newsalert run` (54 cycles) from prompt to mail |
| This repository vs. production code | 2026-11-30 | A separate script fed the same made-up input to this code and to the production code: 13 runs of 15–20 days (770–1,443 articles), three sending modes, injected LLM errors, mail blocks, a late block and a sending-limit error; both given the same criteria file | Author, separate script | Identical in every run: each cycle's result, every LLM prompt, every mail (subject, recipients, reply chain, text and HTML body) and every database table |
| Fresh install | 2026-11-30 | Copy without `.env` or data → `pip install -e ".[test]"` → tests → `demo` → `check` | Author, script | Pass |

The criteria file published here differs from the production one in its examples, the heading of section 1 and four sentences. Real company and person names in example headlines were replaced with made-up ones, and wording that referred to internal feedback or the firm's own clipping service was made general. The numbers above were measured with the production criteria and sending rules in force on each date shown.

## Limitations

- **The grouping check is small.** It covers one day and 68 articles, against a reference that an LLM wrote from headlines. Precision and recall of the topic filter against a lawyer's judgment have not been measured.
- **LLM judgments vary.** Re-running the same day changed 2 articles' outcomes.
- **Only parts of this release ran in production.** Production ran on one Mac with the Claude Code CLI, the NAVER API HUB, and Gmail SMTP and IMAP at fixed addresses. The following were added for this release and are tested only offline: SMTP and IMAP servers other than Gmail, STARTTLS and `SMTP_SECURITY=none`, running without IMAP, the `openapi.naver.com` mode, reading `.env` and passing LLM keys to `claude`, the robots.txt check, the notification fallback outside macOS, the `demo` command and the cron example. Production fetched outlet pages with a browser User-Agent. This release identifies itself and skips pages that robots.txt disallows, so it may replace fewer renamed headlines.
- **Some failures cannot be seen.** Bounce checks read Gmail rejection notices and standard delivery reports. A receiving filter that quarantines mail silently sends no notice.
- **Links can still break.** If an outlet renames a headline after the mail is sent, that mail's search link can come back empty. The next mail of the day carries the corrected title.
- **Search has a cap.** The Naver API returns at most 1,000 results per query. If more articles than that appear for one query between two cycles, for example over a long weekend, the oldest are cut off without a warning.
- **Mondays are long.** The first mail on a Monday carries the weekend. On 2026-11-23 it held 52 stories.
- **The criteria are specific.** They are written in Korean for a competition-law practice in Korea. Other subjects need new criteria and a replay check.
- **Cost was not measured.** LLM use is one call per 40 new articles per cycle. Its cost in money was not tracked.

## License

MIT for the code. No news articles are included. The demo articles, companies and outlets are made up.
