import re
import io
import os
from typing import Optional
from PIL import Image, ImageDraw, ImageFont
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from sites.rx_classifier import is_series_or_copyright

def format_caption(site: str, remote_id: int, source_url: Optional[str] = None, artists: str = "", characters: str = "", tags: str = "", part_index: int = 0, total_parts: int = 1, duplicate_info: Optional[dict] = None) -> str:
    """
    Formats caption containing:
    1. Service name (Rule34 / e621 / Nozomi / Paheal / Xbooru)
    2. Artist name(s)
    3. Character name(s)
    4. Part index (if multi-image post)
    5. Direct source link to the post on the Booru site
    """
    site_names = {
        "rx": "Rule34",
        "en": "e621",
        "rp": "Paheal",
        "nz": "Nozomi",
        "gb": "Gelbooru",
    }
    site_display = site_names.get(site.lower(), site.upper())

    site_line = f"<b>{site_display}</b>"

    artist_list = []
    if artists:
        for a in artists.split(","):
            clean_a = a.strip()
            if clean_a and not is_series_or_copyright(clean_a):
                clean_a = re.sub(r'_\(artist\)$', '', clean_a, flags=re.IGNORECASE)
                artist_list.append(clean_a)
    artist_list = list(dict.fromkeys(artist_list))

    if artist_list:
        art_label = "Artist" if len(artist_list) == 1 else "Artists"
        formatted_artists = ", ".join(f"<code>{a}</code>" for a in artist_list)
        artist_line = f"• <b>{art_label}:</b> {formatted_artists}"
    else:
        artist_line = "• <b>Artist:</b> <code>unknown</code>"

    part_line = f"• <b>Part:</b> <code>{part_index + 1}/{total_parts}</code>" if total_parts > 1 else ""

    # Direct link to the post itself
    if source_url:
        direct_link = source_url
    elif site.lower() == "rx":
        direct_link = f"https://rule34.xxx/index.php?page=post&s=view&id={remote_id}"
    elif site.lower() == "en":
        direct_link = f"https://e621.net/posts/{remote_id}"
    elif site.lower() == "rp":
        direct_link = f"https://rule34.paheal.net/post/view/{remote_id}"
    elif site.lower() == "nz":
        direct_link = f"https://nozomi.la/post/{remote_id}.html"
    elif site.lower() == "gb":
        direct_link = f"https://gelbooru.com/index.php?page=post&s=view&id={remote_id}"
    else:
        direct_link = "#"

    def build_dup_str(info: dict, max_chars: int) -> str:
        if not info:
            return ""
        if isinstance(info, dict) and "links" in info:
            raw_links = list(info["links"])
            included = []
            cur_len = 0
            for idx, lnk in enumerate(raw_links):
                needed = len(lnk) + (2 if included else 0)
                if cur_len + needed > max_chars:
                    rem = len(raw_links) - idx
                    if rem > 0:
                        rem_str = f"(+{rem} more)"
                        if cur_len + len(rem_str) + 2 <= max_chars:
                            included.append(rem_str)
                    break
                included.append(lnk)
                cur_len += needed
            return ", ".join(included)
        elif isinstance(info, dict) and info.get("tg_link"):
            orig_tg = info.get("tg_link") or "#"
            orig_msg_id = info.get("tg_message_id", "")
            return f"<a href='{orig_tg}'>Post #{orig_msg_id}</a>"
        return str(info)

    dup_line = ""
    if duplicate_info:
        dup_str = build_dup_str(duplicate_info, max_chars=400)
        if dup_str:
            dup_line = f"\n<b>Duplicate:</b> {dup_str}"

    source_line = f"\n<a href='{direct_link}'>Source</a>"

    # Calculate fixed non-character length
    other_parts = [site_line, artist_line]
    if part_line:
        other_parts.append(part_line)
    if dup_line:
        other_parts.append(dup_line)
    other_parts.append(source_line)
    fixed_len = sum(len(p) for p in other_parts) + len(other_parts)

    # Parse characters (filtering out any series/franchise tags)
    char_list = []
    if characters:
        for c in characters.split(","):
            clean_c = c.strip()
            if clean_c and not is_series_or_copyright(clean_c):
                char_list.append(clean_c)
    char_list = list(dict.fromkeys(char_list))

    if char_list:
        char_label = "Character" if len(char_list) == 1 else "Characters"
        prefix = f"• <b>{char_label}:</b> "
        avail = max(60, 1014 - fixed_len - len(prefix))

        chosen_chars = []
        cur_len = 0
        for idx, c in enumerate(char_list):
            item_str = f"<code>{c}</code>"
            needed = len(item_str) + (2 if chosen_chars else 0)
            rem_count = len(char_list) - (idx + 1)
            rem_suffix = f" (+{rem_count})" if rem_count > 0 else ""

            if (cur_len + needed + len(rem_suffix) <= avail) or not chosen_chars:
                chosen_chars.append(item_str)
                cur_len += needed
            else:
                rem = len(char_list) - len(chosen_chars)
                if rem > 0:
                    chosen_chars.append(f"(+{rem})")
                break

        char_line = f"{prefix}{', '.join(chosen_chars)}"
    else:
        char_line = "• <b>Character:</b> <code>unknown</code>"

    lines = [site_line, artist_line, char_line]
    if part_line:
        lines.append(part_line)
    if dup_line:
        lines.append(dup_line)
    lines.append(source_line)

    caption = "\n".join(lines)
    if len(caption) <= 1024:
        return caption

    # Dynamically shrink only if string exceeds Telegram's 1024-character caption limit
    reduced_artists = ", ".join(f"<code>{a}</code>" for a in artist_list[:2]) if artist_list else "<code>unknown</code>"
    reduced_chars = ", ".join(f"<code>{c}</code>" for c in char_list[:2]) if char_list else "<code>unknown</code>"
    art_label = "Artist" if len(artist_list[:2]) == 1 else "Artists"
    char_label = "Character" if len(char_list[:2]) == 1 else "Characters"

    reduced_lines = [
        f"<b>{site_display}</b>",
        f"• <b>{art_label}:</b> {reduced_artists}",
        f"• <b>{char_label}:</b> {reduced_chars}"
    ]
    if total_parts > 1:
        reduced_lines.append(f"• <b>Part:</b> <code>{part_index + 1}/{total_parts}</code>")
    if duplicate_info:
        dup_str_red = build_dup_str(duplicate_info, max_chars=250)
        if dup_str_red:
            reduced_lines.append(f"\n<b>Duplicate:</b> {dup_str_red}")
    reduced_lines.append(f"\n<a href='{direct_link}'>Source</a>")

    candidate = "\n".join(reduced_lines)
    if len(candidate) <= 1024:
        return candidate

    # Emergency fallback: truncate to safely fit within 1024 chars without breaking HTML tags
    suffix = f"...\n<a href='{direct_link}'>Source</a>"
    allowed_len = 1010 - len(suffix)
    trimmed = candidate[:allowed_len]
    # Remove any cut-off partial HTML tag at the end (e.g. '<a href=...')
    trimmed = re.sub(r'<[^>]*$', '', trimmed)
    for tag in ("code", "b", "i", "u", "s", "a"):
        open_cnt = len(re.findall(rf'<{tag}(?:\s+[^>]*)?>', trimmed))
        close_cnt = len(re.findall(rf'</{tag}>', trimmed))
        if open_cnt > close_cnt:
            trimmed += f"</{tag}>"
    return f"{trimmed}{suffix}"

def append_duplicate_link(caption: str, new_link: str) -> str:
    """
    Appends a duplicate post link into an existing caption directly before the Source button/link.
    """
    if new_link in caption:
        return caption

    if re.search(r'(?:<b>)?Duplicate:(?:</b>)?', caption):
        return re.sub(
            r'((?:<b>)?Duplicate:(?:</b>)?.*?)(?=\n\n<a href=|\n<a href=|$)',
            r'\1, ' + new_link,
            caption,
            flags=re.DOTALL
        )

    dup_block = f"\n<b>Duplicate:</b> {new_link}\n"
    if "\n<a href=" in caption and "Source</a>" in caption:
        parts = caption.rsplit("\n<a href=", 1)
        return f"{parts[0].rstrip()}\n{dup_block}\n<a href={parts[1].lstrip()}"
    return f"{caption.rstrip()}\n{dup_block}"

def remove_duplicate_from_caption(caption: str, target_msg_id: int) -> tuple[str, bool]:
    """
    Removes the link for target_msg_id from the duplicate list.
    Returns (updated_caption, is_empty), where is_empty=True means no duplicates remain.
    """
    pattern = rf"<a href=['\"][^'\"]*?/{target_msg_id}['\"]>Post #{target_msg_id}</a>"
    if not re.search(pattern, caption):
        return caption, False

    m = re.search(r"((?:⚠️\s*)?(?:<b>)?Duplicate:(?:</b>)?.*?)(?=\n\n<a href=|\n<a href=|$)", caption, flags=re.DOTALL)
    if not m:
        return caption, False

    dup_block = m.group(1)
    new_dup_block = re.sub(rf",\s*{pattern}", "", dup_block)
    new_dup_block = re.sub(rf"{pattern}\s*,\s*", "", new_dup_block)
    new_dup_block = re.sub(pattern, "", new_dup_block)

    if "<a href=" not in new_dup_block:
        cleaned = re.sub(r"\n+(?:⚠️\s*)?(?:<b>)?Duplicate:(?:</b>)?.*?\n+(?=<a href=)", "\n\n", caption, flags=re.DOTALL)
        cleaned = re.sub(r"\n+(?:⚠️\s*)?(?:<b>)?Duplicate:(?:</b>)?.*", "", cleaned, flags=re.DOTALL)
        return cleaned.strip(), True
    else:
        cleaned = caption.replace(dup_block, new_dup_block)
        return cleaned, False

def strip_all_duplicates_from_caption(caption: str) -> str:
    """
    Completely removes any duplicate section from the caption.
    """
    cleaned = re.sub(r"\n+(?:⚠️\s*)?(?:<b>)?Duplicate:(?:</b>)?.*?\n+(?=<a href=)", "\n\n", caption, flags=re.DOTALL)
    cleaned = re.sub(r"\n+(?:⚠️\s*)?(?:<b>)?Duplicate:(?:</b>)?.*", "", cleaned, flags=re.DOTALL)
    return cleaned.strip()

def get_duplicate_kb(post_id: int) -> InlineKeyboardMarkup:
    """
    Returns inline keyboard with Delete and Not a duplicate buttons.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Delete duplicate", callback_data=f"del_dupe:{post_id}"),
            InlineKeyboardButton(text="Not a duplicate", callback_data=f"not_dupe:{post_id}")
        ]
    ])

_DELETED_PLACEHOLDER_BYTES: Optional[bytes] = None

def get_deleted_placeholder_bytes() -> bytes:
    """
    Returns bytes of a 600x600 dark square with centered 'DELETED' text.
    Caches the result in memory and on disk under data/deleted.png.
    """
    global _DELETED_PLACEHOLDER_BYTES
    if _DELETED_PLACEHOLDER_BYTES is not None:
        return _DELETED_PLACEHOLDER_BYTES

    base_dir = os.path.dirname(os.path.dirname(__file__))
    file_path = os.path.join(base_dir, "data", "deleted.png")
    if os.path.exists(file_path):
        try:
            with open(file_path, "rb") as f:
                _DELETED_PLACEHOLDER_BYTES = f.read()
                return _DELETED_PLACEHOLDER_BYTES
        except Exception:
            pass

    size = 600
    img = Image.new("RGB", (size, size), color=(18, 18, 18))
    draw = ImageDraw.Draw(img)

    text = "DELETED"
    font = None
    font_paths = [
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/ttf-dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    ]
    for fp in font_paths:
        if os.path.exists(fp):
            try:
                font = ImageFont.truetype(fp, 64)
                break
            except Exception:
                pass
    if font is None:
        try:
            font = ImageFont.load_default(size=40)
        except TypeError:
            font = ImageFont.load_default()

    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
    except Exception:
        w, h = 200, 50

    draw.text(((size - w) / 2, (size - h) / 2), text, fill=(200, 200, 200), font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    _DELETED_PLACEHOLDER_BYTES = buf.getvalue()

    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb") as f:
            f.write(_DELETED_PLACEHOLDER_BYTES)
    except Exception:
        pass

    return _DELETED_PLACEHOLDER_BYTES

def format_dashboard_rich(topic_name: str, topic_id: int, topics: list = None) -> str:
    """
    Formats the pinned topic dashboard
    """
    suggested_tag = topic_name.lower().strip().replace(" ", "_")
    is_paused = any(t.is_paused for t in topics) if topics else False

    if is_paused:
        toggle_style = "success"
        toggle_label = "Resume"
    else:
        toggle_style = "danger"
        toggle_label = "Pause"

    if not topics:
        html = f"""<p><b>Topic Dashboard:</b> <code>{topic_name}</code></p>
<p>Post collection has not started yet in this topic</p>
<p><b>Commands to start:</b><br/>
• <code>/follow all [tags]</code> — collect from all supported sites<br/>
• <code>/follow rx [tags]</code> — Rule34 only<br/>
• <code>/follow rx,nz [tags]</code> — Rule34 and Nozomi</p>
<p><i>Quick start:</i> <code>/follow all {suggested_tag}</code></p>
<tg-button-row align="left">
  <tg-button type="callback_data" style="{toggle_style}" data="dash:toggle:{topic_id}">{toggle_label}</tg-button>
  <tg-button type="callback_data" style="primary" data="dash:status:{topic_id}">Status</tg-button>
</tg-button-row>"""
        return html.strip()

    topic_lines = []
    for t in topics:
        state_str = "Paused" if t.is_paused else "Active"
        backfill_str = "Complete" if t.backfill_completed else "Downloading..."
        topic_lines.append(
            f"<p>• <b>{t.site.upper()}:</b> <code>{t.tags}</code><br/>"
            f"Status: <b>{state_str}</b> · Archive: <i>{backfill_str}</i></p>"
        )

    topics_html = "\n".join(topic_lines)

    html = f"""<p><b>Topic Dashboard:</b> <code>{topic_name}</code></p>
{topics_html}
<p><i>Use the buttons below to control or commands <code>/follow</code> / <code>/unfollow</code></i></p>
<tg-button-row align="left">
  <tg-button type="callback_data" style="{toggle_style}" data="dash:toggle:{topic_id}">{toggle_label}</tg-button>
  <tg-button type="callback_data" style="primary" data="dash:status:{topic_id}">Status</tg-button>
</tg-button-row>"""
    return html.strip()

def format_ephemeral_status_rich(stats: dict, is_paused: bool, backfill_done: bool) -> str:
    """
    Format Ephemeral Message
    """
    status_str = "Paused" if is_paused else "Active"
    archive_str = "Complete" if backfill_done else "In progress..."
    return f"""<p><b>Topic Status</b> <i>(visible only to you)</i></p>
<p>• <b>Status:</b> {status_str}<br/>
• <b>Archive:</b> {archive_str}</p>
<p>• <b>Collected in DB:</b> {stats.get('total', 0)}<br/>
• <b>Sent:</b> {stats.get('uploaded', 0)}<br/>
• <b>In queue:</b> {stats.get('pending', 0)}<br/>
• <b>Filtered (Blacklist):</b> {stats.get('blacklisted', 0)}<br/>
• <b>Skipped (]50MB):</b> {stats.get('too_large', 0)}<br/>
• <b>Failed:</b> {stats.get('failed', 0)}</p>""".strip()

def get_dashboard_kb(topic_id: int, is_paused: bool = False, is_configured: bool = True) -> InlineKeyboardMarkup:
    """
    Fallback inline keyboard without emojis
    """
    pause_label = "Resume" if is_paused else "Pause"
    buttons = [
        [
            InlineKeyboardButton(text=pause_label, callback_data=f"dash:toggle:{topic_id}"),
            InlineKeyboardButton(text="Status", callback_data=f"dash:status:{topic_id}")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def format_dashboard_text(topic_name: str, topics: list = None) -> str:
    """
    Fallback plain HTML format
    """
    suggested_tag = topic_name.lower().strip().replace(" ", "_")
    if not topics:
        return (
            f"<b>Topic Dashboard:</b> <code>{topic_name}</code>\n\n"
            "Post collection has not started yet in this topic.\n\n"
            "<b>Commands to start:</b>\n"
            "• <code>/follow all [tags]</code> — collect from all supported sites\n"
            "• <code>/follow rx [tags]</code> — Rule34 only\n"
            "• <code>/follow en [tags]</code> — e621 only\n\n"
            f"<i>Quick start:</i> <code>/follow all {suggested_tag}</code>"
        )

    lines = [f"<b>Topic Dashboard:</b> <code>{topic_name}</code>\n"]
    for t in topics:
        state_str = "Paused" if t.is_paused else "Active"
        backfill_str = "Complete" if t.backfill_completed else "Downloading..."
        lines.append(
            f"• <b>{t.site.upper()}:</b> <code>{t.tags}</code>\n"
            f"  Status: <b>{state_str}</b> · Archive: <i>{backfill_str}</i>"
        )

    lines.append(
        "\n<i>Use the buttons below to control or commands <code>/follow</code> / <code>/unfollow</code></i>"
    )
    return "\n".join(lines)

def format_alert_status(stats: dict, is_paused: bool, backfill_done: bool) -> str:
    """
    Plain text format for alert modal (if <= 200 chars)
    """
    status_str = "Paused" if is_paused else "Active"
    archive_str = "Complete" if backfill_done else "Downloading..."
    text = (
        f"TOPIC STATUS\n"
        f"• Status: {status_str} | Archive: {archive_str}\n"
        f"• In DB: {stats.get('total', 0)} | Sent: {stats.get('uploaded', 0)}\n"
        f"• Queue: {stats.get('pending', 0)}\n"
        f"• Blacklist: {stats.get('blacklisted', 0)}\n"
        f"• Skipped (>50MB): {stats.get('too_large', 0)} | Errors: {stats.get('failed', 0)}"
    )
    return text

format_ephemeral_status = format_alert_status

def format_status(topics: list, stats: dict) -> str:
    """
    Formats a clean status report for /status command supporting multiple sites per topic.
    """
    lines = ["<b>Topic Monitoring</b>\n"]
    for t in topics:
        state_str = "Paused" if t.is_paused else "Active"
        backfill_str = "Complete" if t.backfill_completed else "In progress..."
        lines.append(
            f"• <b>Site:</b> <code>{t.site.upper()}</code>\n"
            f"  <b>Tags:</b> <code>{t.tags}</code>\n"
            f"  <b>Status:</b> {state_str} (Archive: {backfill_str})\n"
        )

    lines.append(
        f"<b>Summary Statistics:</b>\n"
        f"• Collected in DB: <b>{stats.get('total', 0)}</b>\n"
        f"• Sent: <b>{stats.get('uploaded', 0)}</b>\n"
        f"• In queue: <b>{stats.get('pending', 0)}</b>\n"
        f"• Filtered (Blacklist): <b>{stats.get('blacklisted', 0)}</b>\n"
        f"• Skipped (]50 MB): <b>{stats.get('too_large', 0)}</b>\n"
        f"• Failed: <b>{stats.get('failed', 0)}</b>"
    )
    return "\n".join(lines)

def format_help_rich() -> str:
    """
    Formats comprehensive help using Telegram Rich Message (<table bordered striped>).
    """
    return """<p><b>Booru Downloader (Telegram Bot) — Commands &amp; Syntax Guide</b></p>

<p><b>Platform Requirements &amp; API Authentication:</b></p>
<table bordered striped>
  <tr>
    <th>Platform</th>
    <th>Code</th>
    <th>API Key</th>
    <th>Cookie</th>
    <th>Access &amp; Requirements</th>
  </tr>
  <tr>
    <td>Rule34.xxx</td>
    <td><code>rx</code></td>
    <td>Optional</td>
    <td>No</td>
    <td>Free open API. Keys increase tag limits</td>
  </tr>
  <tr>
    <td>e621.net</td>
    <td><code>en</code></td>
    <td>Optional</td>
    <td>No</td>
    <td>Free open API. Keys increase tag limits</td>
  </tr>
  <tr>
    <td>rule34.paheal.net</td>
    <td><code>rp</code></td>
    <td>No</td>
    <td>No</td>
    <td>Free open API. No keys needed</td>
  </tr>
  <tr>
    <td>Nozomi.la</td>
    <td><code>nz</code></td>
    <td>No</td>
    <td>No</td>
    <td>Static CDN indexes. No keys needed</td>
  </tr>
  <tr>
    <td>Gelbooru.com</td>
    <td><code>gb</code></td>
    <td><b>Required</b></td>
    <td>No</td>
    <td><code>GELBOORU_API_KEY</code> &amp; User ID</td>
  </tr>
</table>

<p>• <code>all</code> — query all 5 platforms simultaneously<br/>
<i>Sites can be combined using commas: <code>rx,gb</code> or <code>rp,nz</code></i></p>

<p><b>Tag Syntax &amp; Logical Operators (Unified across all sites):</b><br/>
• <b>Logical AND:</b> Space between tags (e.g. <code>/follow rx frieren solo</code>)<br/>
• <b>Logical OR:</b> Pipe <code>|</code> symbol only (e.g. <code>/follow all frieren | frieren_(sousou_no_frieren)</code>)<br/>
• <b>Logical NOT:</b> Minus prefix <code>-</code> on a tag or group (e.g. <code>-animated</code>, <code>-(animated | ai_generated)</code>)<br/>
• <b>Grouping &amp; Precedence:</b> Parentheses <code>(...)</code> supported; tag suffixes like <code>_(series)</code> stay intact. Precedence: <code>NOT &gt; AND &gt; OR</code>. At least one positive tag is required per branch.<br/>
• <b>Rating &amp; Score Filters:</b> <code>rating:explicit</code>, <code>score:&gt;50</code> (<code>rating:safe</code> auto-maps to <code>general</code> on Gelbooru; unsupported sites <code>nz</code>/<code>rp</code> are skipped with a warning)</p>

<p><b>Forum Topic Commands:</b><br/>
• <code>/follow [site(s)|all] [tags]</code> — bind topic to tags and start post collection<br/>
• <code>/status</code> — view topic stats and pending queue<br/>
• <code>/pause [site]</code> / <code>/resume [site]</code> — pause / resume delivery<br/>
• <code>/refetch [site]</code> — resume deep archive backfill from previous position<br/>
• <code>/unfollow [site]</code> — unsubscribe topic<br/>
• <code>/clear [site]</code> — clear pending unposted queue</p>

<p><b>Bot Management &amp; Settings:</b><br/>
• <code>/test [site] [tags]</code> — live API &amp; image download test (e.g. <code>/test gb frieren</code>)<br/>
• <code>/settings</code> — interactive bot configuration (.env parameters, intervals, API keys)<br/>
• <code>/admin</code> — interactive admin panel<br/>
• <code>/bl_add [tags]</code> / <code>/bl_del [tag]</code> / <code>/bl_list</code> — blacklist management<br/>
• <code>/bl_log [dl]</code> — view recent blacklisted posts log</p>""".strip()

def format_help_text() -> str:
    """
    Standard HTML fallback for /help command.
    """
    return """<b>Booru Downloader (Telegram Bot) — Commands &amp; Syntax Guide</b>

<b>Platform Requirements &amp; Authentication:</b>
<pre>
┌──────────────┬──────┬──────────┬──────────┐
│ Platform     │ Code │ API Key  │ Cookie   │
├──────────────┼──────┼──────────┼──────────┤
│ Rule34.xxx   │ rx   │ Optional │ No       │
│ e621.net     │ en   │ Optional │ No       │
│ Paheal       │ rp   │ No       │ No       │
│ Nozomi.la    │ nz   │ No       │ No       │
│ Gelbooru     │ gb   │ Required │ No       │
└──────────────┴──────┴──────────┴──────────┘
</pre>
• <code>rx</code>, <code>en</code>, <code>rp</code>, <code>nz</code>: Work out of the box without extra setup.
• <code>gb</code>: <b>Strictly requires</b> <code>GELBOORU_API_KEY</code> &amp; <code>GELBOORU_USER_ID</code> (free in Gelbooru profile).

• <code>all</code> — query all 5 platforms simultaneously
<i>Sites can be combined using commas: <code>rx,gb</code> or <code>rp,nz</code></i>

<b>Tag Syntax &amp; Logical Operators (Unified across all sites):</b>
• <b>Logical AND:</b> Space between tags (e.g. <code>/follow rx frieren solo</code>)
• <b>Logical OR:</b> Pipe symbol <code>|</code> only (e.g. <code>/follow all frieren | frieren_(sousou_no_frieren)</code>)
• <b>Logical NOT:</b> Minus prefix <code>-</code> on a tag or group (e.g. <code>-animated</code>, <code>-(animated | ai_generated)</code>)
• <b>Grouping &amp; Precedence:</b> Parentheses <code>(...)</code> supported; tag suffixes like <code>_(series)</code> stay intact. Precedence: <code>NOT &gt; AND &gt; OR</code>. At least one positive tag is required per branch.
• <b>Filters:</b> <code>rating:explicit</code>, <code>score:&gt;50</code> (<code>rating:safe</code> auto-maps to <code>general</code> on Gelbooru; unsupported sites <code>nz</code>/<code>rp</code> are skipped with a warning)

<b>Forum Topic Commands:</b>
• <code>/follow [site(s)|all] [tags]</code> — bind topic to tags and start post collection
• <code>/status</code> — view topic stats and pending queue
• <code>/pause [site]</code> / <code>/resume [site]</code> — pause / resume delivery
• <code>/refetch [site]</code> — resume deep archive backfill from previous position
• <code>/unfollow [site]</code> — unsubscribe topic
• <code>/clear [site]</code> — clear pending unposted queue

<b>Bot Management (Admins):</b>
• <code>/test [site] [tags]</code> — live API &amp; image download test (e.g. <code>/test</code> or <code>/test gb frieren</code>)
• <code>/settings</code> — interactive bot configuration (.env parameters, intervals, API keys)
• <code>/admin</code> — interactive admin panel
• <code>/bl_add [tags]</code> / <code>/bl_del [tag]</code> / <code>/bl_list</code> — blacklist management
• <code>/bl_log [dl]</code> — view recent blacklisted posts log""".strip()

def format_test_results_rich(results: list[dict], tags: str) -> str:
    """
    Formats multi-platform diagnostic test results as a rich HTML table.
    """
    total = len(results)
    passed = sum(1 for r in results if r.get("status") == "PASS")
    warnings = sum(1 for r in results if r.get("status") == "WARN")
    failed = sum(1 for r in results if r.get("status") == "FAIL")

    rows = []
    hints = []

    for r in results:
        site_name = r.get("name", r.get("site", "").upper())
        status = r.get("status", "FAIL")
        api_time = f"{r['api_time']:.2f}s" if r.get("api_time") is not None else "—"
        cdn_time = f"{r['cdn_time']:.2f}s" if r.get("cdn_time") is not None else "—"

        if status == "PASS":
            status_html = "<b>PASS</b>"
        elif status == "WARN":
            status_html = f"<b>WARN</b> ({r.get('details', '')})"
        else:
            status_html = f"<b>FAIL</b> ({r.get('details', 'Error')})"

        if r.get("error_hint"):
            hints.append(f"• <b>{site_name}:</b> {r['error_hint']}")

        rows.append(f"""  <tr>
    <td>{site_name}</td>
    <td><code>{r.get('site')}</code></td>
    <td>{api_time}</td>
    <td>{cdn_time}</td>
    <td>{status_html}</td>
  </tr>""")

    table_rows = "\n".join(rows)

    hints_section = ""
    if hints:
        hints_html = "<br/>\n".join(hints)
        hints_section = f"\n\n<p><b>Diagnostic Notes:</b><br/>\n{hints_html}</p>"

    summary_text = f"<b>Summary:</b> {passed}/{total} platforms operational"
    if warnings:
        summary_text += f", {warnings} warnings"
    if failed:
        summary_text += f", {failed} issues detected"

    html = f"""<p><b>Platform Diagnostics</b> (Tag: <code>{tags}</code>)</p>

<table bordered striped>
  <tr>
    <th>Platform</th>
    <th>Code</th>
    <th>API</th>
    <th>CDN</th>
    <th>Status</th>
  </tr>
{table_rows}
</table>

<p>{summary_text}</p>{hints_section}"""
    return html.strip()

def format_test_results_text(results: list[dict], tags: str) -> str:
    """
    Standard HTML ASCII table fallback for platform diagnostics.
    """
    total = len(results)
    passed = sum(1 for r in results if r.get("status") == "PASS")
    warnings = sum(1 for r in results if r.get("status") == "WARN")
    failed = sum(1 for r in results if r.get("status") == "FAIL")

    table_lines = [
        "┌──────────────┬──────┬──────────┬──────────┬──────────────┐",
        "│ Platform     │ Code │ API Time │ CDN Time │ Status       │",
        "├──────────────┼──────┼──────────┼──────────┼──────────────┤"
    ]
    hints = []
    for r in results:
        name = r.get("name", r.get("site", "").upper())[:12].ljust(12)
        code = r.get("site", "")[:4].ljust(4)
        api_t = (f"{r['api_time']:.2f}s" if r.get("api_time") is not None else "—").ljust(8)
        cdn_t = (f"{r['cdn_time']:.2f}s" if r.get("cdn_time") is not None else "—").ljust(8)
        status = r.get("status", "FAIL")[:12].ljust(12)
        table_lines.append(f"│ {name} │ {code} │ {api_t} │ {cdn_t} │ {status} │")
        if r.get("error_hint"):
            hints.append(f"• <b>{r.get('name', code)}:</b> {r['error_hint']}")
    table_lines.append("└──────────────┴──────┴──────────┴──────────┴──────────────┘")

    hints_section = ""
    if hints:
        hints_section = "\n\n<b>Diagnostic Notes:</b>\n" + "\n".join(hints)

    summary = f"<b>Summary:</b> {passed}/{total} platforms operational"
    if warnings:
        summary += f", {warnings} warnings"
    if failed:
        summary += f", {failed} issues detected"

    return f"<b>Platform Diagnostics</b> (Tag: <code>{tags}</code>)\n\n<pre>\n" + "\n".join(table_lines) + f"\n</pre>\n\n{summary}{hints_section}"

