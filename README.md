# Booru Downloader (Telegram Bot)

A self-hosted asynchronous daemon that monitors booru imageboards, archives media into Telegram forum topics, normalizes video formats, and cross-links duplicates.

---

## Overview

Booru Downloader runs as an unattended background service designed for Telegram supergroups with forum topics enabled. Each forum topic can be bound to one or more booru search queries. The service maintains an internal SQLite database, manages historical archive backfilling, and schedules continuous polling.

The architecture decouples scraping from delivery through a producer-consumer model:

```
[Booru APIs] ---> Collector Worker ---> [SQLite Queue] ---> Sender Worker ---> [Telegram Topics]
                        |                                          |
                (Blacklist Filter)                       (pHash / Transcoding)
```

- **Collector:** Fetches metadata from configured booru endpoints, validates tags against the blacklist, tracks archive backfill pagination, and registers pending posts.
- **Sender:** Downloads media files, calculates binary MD5 and perceptual hashes (pHash), normalizes animated media to H.264/AAC MP4 containers, uploads files to Telegram, and manages cross-post duplicate links.
- **Dispatcher:** Handles bot commands, inline keyboards, interactive topic dashboards, and blacklist administration.

---

## Key Capabilities

### Fair Queue Scheduling
Pending posts are dispatched across active topics using a circular round-robin scheduler. This prevents high-volume or older tag archives from monopolizing the delivery queue, ensuring every followed topic receives steady updates.

### Native pHash Deduplication
Images are checked against existing topic uploads using both exact file MD5 and 64-bit perceptual hashing. pHash Hamming distance is computed using native bitwise popcount operations. Detected duplicates are cross-linked in message captions with inline action controls.

### Transient Media Buffering
Media files are downloaded sequentially to a temporary buffer and deleted immediately after delivery or failure. The bot does not retain an image cache on disk.

### Video and Animation Normalization
WebM, GIF, and MOV files are transcoded to Telegram-compliant MP4 containers (H.264 video, YUV420p, even dimensions, +faststart flags, and silent AAC audio tracks for silent sources) using FFmpeg subprocesses with timeout protection.

### Error Recovery and Rate Limiting
Network failures during downloads trigger a 60-second cooldown per post, preventing single broken remote URLs from blocking the queue. Hard failures are tracked and retried automatically on a periodic schedule. Deliveries to Telegram adhere to strict interval pacing to prevent API flood limits.

---

## Supported Sources

| Code | Platform | Base URL | Search Capabilities | Authentication |
| :--- | :--- | :--- | :--- | :--- |
| `gb` | Gelbooru | `gelbooru.com` | Single tag, multi-tag AND, logical OR (`\|`) | Required (`GELBOORU_API_KEY`, `GELBOORU_USER_ID`) |
| `rx` | Rule34 | `rule34.xxx` | Single tag, multi-tag AND, logical OR (`\|`), negation (`-tag`) | Optional (`RX_API_KEY`, `RX_USER_ID`) |
| `en` | e621 | `e621.net` | Single tag, multi-tag AND, negation (`-tag`), rating | Optional (`EN_LOGIN`, `EN_API_KEY`) |
| `rp` | Paheal | `rule34.paheal.net` | Single tag, multi-tag AND | None |
| `nz` | Nozomi | `nozomi.la` | Single tag, multi-tag AND, logical OR (`\|`), negation (`-tag`) | None (custom origin resolver) |
| `all`| Aggregated | All above | Broadcasts query across all five platforms | Inherits platform requirements |

Multiple source codes can be combined with commas: `rx,gb` or `rp,nz`.

---

## Requirements

- Python 3.10 or higher
- FFmpeg (compiled with `libx264` and `aac`)
- SQLite 3.35 or higher

---

## Installation

1. Clone repository:
   ```bash
   git clone https://github.com/avxan/booru_downloader_telegram.git
   cd booru_downloader_telegram
   ```

2. Create virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

4. Verify FFmpeg installation:
   ```bash
   ffmpeg -version
   ffprobe -version
   ```

5. Configure environment variables:
   ```bash
   cp .env.example .env
   nano .env
   ```

---

## Configuration

Settings are loaded from `.env` on startup. Modifiable runtime settings can also be updated live through the `/settings` command.

| Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `BOT_TOKEN` | string | *required* | Telegram bot authentication token from @BotFather |
| `CHAT_ID` | integer | `0` | Default Telegram supergroup ID (format: `-100...`) |
| `ADMIN_IDS` | string | `""` | Comma-separated list of Telegram user IDs authorized to manage topics and configuration |
| `SEND_INTERVAL_SECONDS` | float | `3.5` | Minimum delay between consecutive Telegram message deliveries |
| `SCRAPE_INTERVAL_SECONDS` | float | `2.0` | Delay between consecutive page requests to booru APIs during collection |
| `POLL_INTERVAL_MINUTES` | float | `60.0` | Interval between update checks for topics whose archive backfill is complete |
| `GELBOORU_API_KEY` | string | `""` | Gelbooru API key (required for `gb` queries) |
| `GELBOORU_USER_ID` | string | `""` | Gelbooru User ID (required for `gb` queries) |
| `RX_API_KEY` | string | `""` | Rule34 API key |
| `RX_USER_ID` | string | `""` | Rule34 User ID |
| `EN_LOGIN` | string | `""` | e621 username |
| `EN_API_KEY` | string | `""` | e621 API key |
| `EXTRA_BLACKLIST_TAGS` | string | `""` | Comma-separated list of additional tags to block at runtime |

---

## Telegram Setup

1. Open Telegram and create a supergroup.
2. Open group settings and enable **Topics**.
3. Add your bot to the group as an **Administrator** with the following permissions:
   - Manage Topics
   - Post Messages
   - Edit Messages
   - Delete Messages
   - Pin Messages

---

## Command Reference

### Topic Commands

These commands must be sent inside the target forum topic:

- `/follow [site|all] <tags>`
  Binds the topic to one or more tags on the specified booru source. Multiple sources can be bound to the same topic.
  ```text
  /follow all frieren | frieren_(sousou_no_frieren)
  /follow all frieren
  ```
- `/status`
  Displays topic statistics including total collected posts, uploaded count, pending queue size, and blacklisted items.
- `/pause [site]`
  Temporarily halts post delivery for the topic (or a specific site within the topic).
- `/resume [site]`
  Resumes post delivery for the topic.
- `/unfollow [site]`
  Removes the subscription and deletes related pending items from the database. Can also be called from General chat with a topic ID: `/unfollow <topic_id> [site]`.
- `/clear [site]`
  Purges all unposted media files currently waiting in the topic queue.

### General and Diagnostic Commands

- `/start`
  Displays the welcome menu and bot status.
- `/help`
  Displays the command reference and interactive query guide.
- `/test [site|all] [tag]`
  Runs live connection and latency diagnostics across booru APIs and CDN downloads (defaults to testing all platforms with tag `frieren`).

### Admin and Moderation Commands

- `/admin`
  Opens the interactive administrative control panel.
- `/settings`
  Displays current `.env` configuration values with inline editing capabilities.
- `/bl_list`
  Lists all currently active blacklisted tags.
- `/bl_add <tags>`
  Adds tags to the global blacklist file (`blacklist.txt`).
  ```text
  /bl_add tag1, tag2, tag3
  ```
- `/bl_del <tag>`
  Removes a tag from the global blacklist.
- `/bl_log [dl]`
  Shows recently filtered items with source links, or provides a direct download of `data/blacklist.log`.

---

## Database Architecture

Data is stored locally in SQLite (`data/bot.db`) operating in WAL (Write-Ahead Logging) mode with synchronous settings tuned for low latency and bounded page caching.

- `topics`: Tracks registered forum topics, target sources, query strings, and backfill progress.
- `posts`: Stores post records, metadata, source URLs, delivery status, file sizes, MD5 hashes, and perceptual hashes.
- `post_duplicates`: Manages bidirectional duplicate links between posts within the same forum thread.
- `duplicate_whitelist`: Stores explicit overrides where an administrator marked two matched posts as non-duplicates.
- `topic_meta`: Records metadata including pinned dashboard message IDs and custom topic naming.
- `post_votes`: Stores member votes (upvotes/downvotes) submitted via inline buttons under posted media.

---

## Deployment with Systemd

To run Booru Downloader as a managed background service:

1. Create a service file at `/etc/systemd/system/booru-downloader.service`:
   ```ini
   [Unit]
   Description=Booru Downloader Telegram Bot Service
   After=network.target

   [Service]
   Type=simple
   User=user
   WorkingDirectory=/home/user/booru_downloader_telegram
   ExecStart=/home/user/booru_downloader_telegram/run.sh
   Restart=always
   RestartSec=5
   Nice=10
   CPUQuota=80%
   StandardOutput=journal
   StandardError=journal

   [Install]
   WantedBy=multi-user.target
   ```

2. Reload systemd daemon and enable service:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now booru-downloader.service
   ```

3. Monitor service logs:
   ```bash
   journalctl -u booru-downloader.service -f
   ```

---

## License

This project is released under the MIT License. See [LICENSE](LICENSE) for details.
