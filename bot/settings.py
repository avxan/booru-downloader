import logging
import config
from aiogram import Router, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

logger = logging.getLogger(__name__)
router = Router()

async def safe_edit_text(message: types.Message, text: str, reply_markup=None, parse_mode: str = "HTML"):
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise

class SettingStates(StatesGroup):
    waiting_for_poll_custom = State()
    waiting_for_send_custom = State()
    waiting_for_scrape_custom = State()
    waiting_for_chat_id = State()
    waiting_for_admin_ids = State()
    waiting_for_rx_user_id = State()
    waiting_for_rx_api_key = State()
    waiting_for_en_login = State()
    waiting_for_en_api_key = State()
    waiting_for_gb_user_id = State()
    waiting_for_gb_api_key = State()

async def is_admin(user_id: int) -> bool:
    return bool(config.ADMIN_IDS and user_id in config.ADMIN_IDS)

def mask_secret(val: str) -> str:
    if not val:
        return "<i>Not set</i>"
    if len(val) <= 8:
        return f"<code>{val[:2]}••••{val[-2:]}</code>"
    return f"<code>{val[:4]}••••{val[-4:]}</code>"

def get_settings_text() -> str:
    rx_auth = f"ID: <code>{config.RX_USER_ID or 'Not set'}</code> | Key: {mask_secret(config.RX_API_KEY)}"
    en_auth = f"User: <code>{config.EN_LOGIN or 'Not set'}</code> | Key: {mask_secret(config.EN_API_KEY)}"
    gb_auth = f"ID: <code>{config.GELBOORU_USER_ID or 'Not set'}</code> | Key: {mask_secret(config.GELBOORU_API_KEY)}"
    admins = ", ".join(map(str, config.ADMIN_IDS)) if config.ADMIN_IDS else "<i>None</i>"
    chat_id = f"<code>{config.DEFAULT_CHAT_ID}</code>" if config.DEFAULT_CHAT_ID else "<i>Not set</i>"

    return (
        "<b>Bot Configuration (.env)</b>\n\n"
        "<b>Delays &amp; Intervals:</b>\n"
        f"• <b>Poll Interval:</b> <code>{config.POLL_INTERVAL_MINUTES:g} min</code> <i>(completed topics check)</i>\n"
        f"• <b>Send Delay:</b> <code>{config.SEND_INTERVAL_SECONDS:g}s</code> <i>(Telegram rate limit)</i>\n"
        f"• <b>Scrape Delay:</b> <code>{config.SCRAPE_INTERVAL_SECONDS:g}s</code> <i>(Booru API delay)</i>\n\n"
        "<b>Telegram Target:</b>\n"
        f"• <b>Default Chat ID:</b> {chat_id}\n"
        f"• <b>Admin IDs:</b> <code>{admins}</code>\n\n"
        "<b>Booru API &amp; Auth:</b>\n"
        f"• <b>Rule34:</b> {rx_auth}\n"
        f"• <b>e621:</b> {en_auth}\n"
        f"• <b>Gelbooru:</b> {gb_auth}\n\n"
        "<i>Select a setting below to edit:</i>"
    )

def get_settings_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⏱ Poll Interval", callback_data="set:poll"),
            InlineKeyboardButton(text="⚡ Send Delay", callback_data="set:send"),
        ],
        [
            InlineKeyboardButton(text="🔍 Scrape Delay", callback_data="set:scrape"),
            InlineKeyboardButton(text="👥 Admin IDs", callback_data="set:admins"),
        ],
        [
            InlineKeyboardButton(text="💬 Default Chat ID", callback_data="set:chat"),
        ],
        [
            InlineKeyboardButton(text="🔑 Rule34 Auth", callback_data="set:rx"),
            InlineKeyboardButton(text="🔑 e621 Auth", callback_data="set:en"),
        ],
        [
            InlineKeyboardButton(text="🔑 Gelbooru Auth", callback_data="set:gb"),
        ],
        [
            InlineKeyboardButton(text="🔄 Reload .env", callback_data="set:reload"),
            InlineKeyboardButton(text="« Back to Admin", callback_data="admin:menu"),
        ]
    ])

def get_back_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Cancel", callback_data="set:cancel")]
    ])

# ---------------- COMMANDS ----------------

@router.message(Command("settings"))
async def cmd_settings(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.reply("You do not have access to bot settings")
        return

    # Check if run in private chat
    if message.chat.type != "private":
        bot_info = await message.bot.get_me()
        bot_user = bot_info.username or "archiveragent"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Open in Private Chat", url=f"https://t.me/{bot_user}?start=settings")]
        ])
        await message.reply(
            "Bot settings contain sensitive authentication credentials and API keys.\n"
            "Please configure them in a private chat with the bot:",
            reply_markup=kb
        )
        return

    await state.clear()
    await message.reply(get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")

# Callback from admin menu: settings:main
@router.callback_query(F.data == "settings:main")
async def cb_settings_main(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Access denied", show_alert=True)
        return

    if callback.message.chat.type != "private":
        bot_info = await callback.bot.get_me()
        bot_user = bot_info.username or "archiveragent"
        await callback.answer(
            f"Please manage settings in private chat: @{bot_user}",
            show_alert=True
        )
        return

    await state.clear()
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "set:cancel")
async def cb_settings_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    await callback.answer("Cancelled")

@router.callback_query(F.data == "set:reload")
async def cb_settings_reload(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Access denied", show_alert=True)
        return
    config.reload_config()
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    await callback.answer("Configuration reloaded from .env file", show_alert=True)

# ---------------- POLL INTERVAL ----------------

@router.callback_query(F.data == "set:poll")
async def cb_set_poll(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Access denied", show_alert=True)
        return

    text = (
        f"<b>Poll Interval Setting</b>\n\n"
        f"Current interval: <b>{config.POLL_INTERVAL_MINUTES:g} minutes</b>\n\n"
        f"This controls how often the collector checks Booru sites for new posts in completed topics. "
        f"A higher interval (e.g. 30–60 min) prevents rate limits and API bans.\n\n"
        f"Choose a preset or enter a custom duration:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="15 min", callback_data="set:poll:val:15"),
            InlineKeyboardButton(text="30 min", callback_data="set:poll:val:30"),
        ],
        [
            InlineKeyboardButton(text="60 min", callback_data="set:poll:val:60"),
            InlineKeyboardButton(text="120 min", callback_data="set:poll:val:120"),
        ],
        [
            InlineKeyboardButton(text="Custom Minutes", callback_data="set:poll:custom"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.startswith("set:poll:val:"))
async def cb_set_poll_val(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    val_str = callback.data.split(":")[-1]
    try:
        val = float(val_str)
        config.update_env_setting("POLL_INTERVAL_MINUTES", f"{val:g}")
        await callback.answer(f"Poll interval updated to {val:g} min", show_alert=True)
        await callback.message.edit_text(get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    except Exception as e:
        await callback.answer(f"Error: {e}", show_alert=True)

@router.callback_query(F.data == "set:poll:custom")
async def cb_set_poll_custom(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_poll_custom)
    text = (
        f"<b>Custom Poll Interval</b>\n\n"
        f"Current interval: <b>{config.POLL_INTERVAL_MINUTES:g} minutes</b>\n\n"
        f"Send the number of minutes (e.g. <code>45</code> or <code>90</code>):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_poll_custom)
async def process_poll_custom(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    text = (message.text or "").strip()
    try:
        val = float(text)
        if val <= 0:
            await message.reply("Interval must be a positive number greater than 0")
            return
        config.update_env_setting("POLL_INTERVAL_MINUTES", f"{val:g}")
        await state.clear()
        await message.reply(
            f"Poll interval successfully set to <b>{val:g} minutes</b>",
            reply_markup=get_settings_main_kb(),
            parse_mode="HTML"
        )
    except ValueError:
        await message.reply("Invalid number. Please enter a valid number of minutes (e.g. <code>45</code>):", parse_mode="HTML")

# ---------------- SEND DELAY ----------------

@router.callback_query(F.data == "set:send")
async def cb_set_send(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return

    text = (
        f"<b>Telegram Send Delay</b>\n\n"
        f"Current delay: <b>{config.SEND_INTERVAL_SECONDS:g} seconds</b>\n\n"
        f"Safe interval between messages sent to Telegram to avoid FloodWait (20 msgs/min per group limit).\n\n"
        f"Choose a preset or enter a custom delay:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="2.5s", callback_data="set:send:val:2.5"),
            InlineKeyboardButton(text="3.0s", callback_data="set:send:val:3.0"),
        ],
        [
            InlineKeyboardButton(text="3.5s (Default)", callback_data="set:send:val:3.5"),
            InlineKeyboardButton(text="5.0s", callback_data="set:send:val:5.0"),
        ],
        [
            InlineKeyboardButton(text="Custom Seconds", callback_data="set:send:custom"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.startswith("set:send:val:"))
async def cb_set_send_val(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    val_str = callback.data.split(":")[-1]
    try:
        val = float(val_str)
        config.update_env_setting("SEND_INTERVAL_SECONDS", f"{val:g}")
        await callback.answer(f"Send delay updated to {val:g}s", show_alert=True)
        await callback.message.edit_text(get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    except Exception as e:
        await callback.answer(f"Error: {e}", show_alert=True)

@router.callback_query(F.data == "set:send:custom")
async def cb_set_send_custom(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_send_custom)
    text = (
        f"<b>Custom Send Delay</b>\n\n"
        f"Current delay: <b>{config.SEND_INTERVAL_SECONDS:g} seconds</b>\n\n"
        f"Send the delay in seconds (recommended <code>3.0</code> – <code>5.0</code>):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_send_custom)
async def process_send_custom(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    try:
        val = float((message.text or "").strip())
        if val < 0.5:
            await message.reply("Delay must be at least 0.5 seconds for safety")
            return
        config.update_env_setting("SEND_INTERVAL_SECONDS", f"{val:g}")
        await state.clear()
        await message.reply(
            f"Send delay successfully set to <b>{val:g} seconds</b>",
            reply_markup=get_settings_main_kb(),
            parse_mode="HTML"
        )
    except ValueError:
        await message.reply("Invalid number. Please enter a valid number of seconds (e.g. <code>3.5</code>):", parse_mode="HTML")

# ---------------- SCRAPE DELAY ----------------

@router.callback_query(F.data == "set:scrape")
async def cb_set_scrape(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return

    text = (
        f"<b>Booru Scrape Delay</b>\n\n"
        f"Current delay: <b>{config.SCRAPE_INTERVAL_SECONDS:g} seconds</b>\n\n"
        f"Delay between consecutive HTTP requests to Booru sites during scraping to avoid 429 rate limits.\n\n"
        f"Choose a preset or enter a custom delay:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="1.0s", callback_data="set:scrape:val:1.0"),
            InlineKeyboardButton(text="1.5s", callback_data="set:scrape:val:1.5"),
        ],
        [
            InlineKeyboardButton(text="2.0s (Default)", callback_data="set:scrape:val:2.0"),
            InlineKeyboardButton(text="3.0s", callback_data="set:scrape:val:3.0"),
        ],
        [
            InlineKeyboardButton(text="Custom Seconds", callback_data="set:scrape:custom"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.startswith("set:scrape:val:"))
async def cb_set_scrape_val(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    val_str = callback.data.split(":")[-1]
    try:
        val = float(val_str)
        config.update_env_setting("SCRAPE_INTERVAL_SECONDS", f"{val:g}")
        await callback.answer(f"Scrape delay updated to {val:g}s", show_alert=True)
        await callback.message.edit_text(get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")
    except Exception as e:
        await callback.answer(f"Error: {e}", show_alert=True)

@router.callback_query(F.data == "set:scrape:custom")
async def cb_set_scrape_custom(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_scrape_custom)
    text = (
        f"<b>Custom Scrape Delay</b>\n\n"
        f"Current delay: <b>{config.SCRAPE_INTERVAL_SECONDS:g} seconds</b>\n\n"
        f"Send the delay in seconds (recommended <code>1.5</code> – <code>3.0</code>):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_scrape_custom)
async def process_scrape_custom(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    try:
        val = float((message.text or "").strip())
        if val < 0.5:
            await message.reply("Delay must be at least 0.5 seconds for safety")
            return
        config.update_env_setting("SCRAPE_INTERVAL_SECONDS", f"{val:g}")
        await state.clear()
        await message.reply(
            f"Scrape delay successfully set to <b>{val:g} seconds</b>",
            reply_markup=get_settings_main_kb(),
            parse_mode="HTML"
        )
    except ValueError:
        await message.reply("Invalid number. Please enter a valid number of seconds (e.g. <code>2.0</code>):", parse_mode="HTML")

# ---------------- DEFAULT CHAT ID ----------------

@router.callback_query(F.data == "set:chat")
async def cb_set_chat(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_chat_id)
    text = (
        f"<b>Default Telegram Group Chat ID</b>\n\n"
        f"Current: <code>{config.DEFAULT_CHAT_ID}</code>\n\n"
        f"Send the new Telegram Supergroup ID (typically a negative number starting with <code>-100...</code>):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_chat_id)
async def process_chat_id(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    text = (message.text or "").strip()
    try:
        val = int(text)
        config.update_env_setting("CHAT_ID", str(val))
        await state.clear()
        await message.reply(
            f"Default Chat ID successfully updated to <code>{val}</code>",
            reply_markup=get_settings_main_kb(),
            parse_mode="HTML"
        )
    except ValueError:
        await message.reply("Invalid chat ID format. Please send an integer (e.g. <code>-1001234567890</code>):", parse_mode="HTML")

# ---------------- ADMIN IDS ----------------

@router.callback_query(F.data == "set:admins")
async def cb_set_admins(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_admin_ids)
    curr = ", ".join(map(str, config.ADMIN_IDS)) if config.ADMIN_IDS else "None"
    text = (
        f"<b>Bot Admin User IDs</b>\n\n"
        f"Current: <code>{curr}</code>\n\n"
        f"Send comma-separated Telegram User IDs who are allowed to control the bot and access settings:\n"
        f"<i>(Example: <code>{callback.from_user.id}, 123456789</code>)</i>"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_admin_ids)
async def process_admin_ids(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    valid_ids = []
    for p in parts:
        if p.isdigit():
            valid_ids.append(int(p))
        else:
            await message.reply(f"Invalid user ID: <code>{p}</code>. All IDs must be numeric", parse_mode="HTML")
            return

    if not valid_ids:
        await message.reply("At least one admin user ID must be provided")
        return

    # Check that current user does not accidentally lock themselves out
    if message.from_user.id not in valid_ids:
        await message.reply(
            f"Warning: Your current Telegram User ID (<code>{message.from_user.id}</code>) is not in the list! "
            f"Please include your ID so you do not lock yourself out",
            parse_mode="HTML"
        )
        return

    val_str = ",".join(map(str, valid_ids))
    config.update_env_setting("ADMIN_IDS", val_str)
    await state.clear()
    await message.reply(
        f"Admin IDs successfully updated to: <code>{val_str}</code>",
        reply_markup=get_settings_main_kb(),
        parse_mode="HTML"
    )

# ---------------- RULE34 AUTH ----------------

@router.callback_query(F.data == "set:rx")
async def cb_set_rx(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return

    text = (
        f"<b>Rule34.xxx API Credentials</b>\n\n"
        f"• <b>User ID:</b> <code>{config.RX_USER_ID or 'Not set'}</code>\n"
        f"• <b>API Key:</b> {mask_secret(config.RX_API_KEY)}\n\n"
        f"Credentials allow higher rate limits and tag type queries on Rule34"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Edit User ID", callback_data="set:rx:uid"),
            InlineKeyboardButton(text="Edit API Key", callback_data="set:rx:key"),
        ],
        [
            InlineKeyboardButton(text="Clear Rule34 Auth", callback_data="set:rx:clear"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "set:rx:uid")
async def cb_set_rx_uid(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_rx_user_id)
    text = (
        f"<b>Rule34 User ID</b>\n\n"
        f"Current: <code>{config.RX_USER_ID or 'Not set'}</code>\n\n"
        f"Send your Rule34 numeric User ID:"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_rx_user_id)
async def process_rx_uid(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("RX_USER_ID", val)
    await state.clear()
    await message.reply(f"Rule34 User ID set to: <code>{val}</code>", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:rx:key")
async def cb_set_rx_key(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_rx_api_key)
    text = (
        f"<b>Rule34 API Key</b>\n\n"
        f"Current: {mask_secret(config.RX_API_KEY)}\n\n"
        f"Send your Rule34 API Key (hex token from your Rule34 account page):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_rx_api_key)
async def process_rx_key(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("RX_API_KEY", val)
    await state.clear()
    await message.reply(f"Rule34 API Key updated ({mask_secret(val)})", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:rx:clear")
async def cb_set_rx_clear(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    config.update_env_setting("RX_USER_ID", "")
    config.update_env_setting("RX_API_KEY", "")
    await callback.answer("Rule34 credentials cleared", show_alert=True)
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")

# ---------------- E621 AUTH ----------------

@router.callback_query(F.data == "set:en")
async def cb_set_en(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return

    text = (
        f"<b>e621.net API Credentials</b>\n\n"
        f"• <b>Login:</b> <code>{config.EN_LOGIN or 'Not set'}</code>\n"
        f"• <b>API Key:</b> {mask_secret(config.EN_API_KEY)}\n\n"
        f"Credentials allow authenticated API requests on e621"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Edit Login", callback_data="set:en:login"),
            InlineKeyboardButton(text="Edit API Key", callback_data="set:en:key"),
        ],
        [
            InlineKeyboardButton(text="Clear e621 Auth", callback_data="set:en:clear"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "set:en:login")
async def cb_set_en_login(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_en_login)
    text = (
        f"<b>e621 Login Username</b>\n\n"
        f"Current: <code>{config.EN_LOGIN or 'Not set'}</code>\n\n"
        f"Send your e621 username:"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_en_login)
async def process_en_login(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("EN_LOGIN", val)
    await state.clear()
    await message.reply(f"e621 Login set to: <code>{val}</code>", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:en:key")
async def cb_set_en_key(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_en_api_key)
    text = (
        f"<b>e621 API Key</b>\n\n"
        f"Current: {mask_secret(config.EN_API_KEY)}\n\n"
        f"Send your e621 API Key (from Manage API Access on e621):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_en_api_key)
async def process_en_key(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("EN_API_KEY", val)
    await state.clear()
    await message.reply(f"e621 API Key updated ({mask_secret(val)})", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:en:clear")
async def cb_set_en_clear(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    config.update_env_setting("EN_LOGIN", "")
    config.update_env_setting("EN_API_KEY", "")
    await callback.answer("e621 credentials cleared", show_alert=True)
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")

# ---------------- GELBOORU AUTH ----------------

@router.callback_query(F.data == "set:gb")
async def cb_set_gb(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return

    text = (
        f"<b>Gelbooru API Credentials</b>\n\n"
        f"• <b>User ID:</b> <code>{config.GELBOORU_USER_ID or 'Not set'}</code>\n"
        f"• <b>API Key:</b> {mask_secret(config.GELBOORU_API_KEY)}\n\n"
        f"⚠️ <b>Important:</b> Gelbooru strictly requires API credentials; anonymous requests return 401 Unauthorized.\n"
        f"Get your free key on Gelbooru: <i>Options → My Account / API</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Edit User ID", callback_data="set:gb:uid"),
            InlineKeyboardButton(text="Edit API Key", callback_data="set:gb:key"),
        ],
        [
            InlineKeyboardButton(text="Clear Gelbooru Auth", callback_data="set:gb:clear"),
        ],
        [
            InlineKeyboardButton(text="« Back", callback_data="settings:main"),
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "set:gb:uid")
async def cb_set_gb_uid(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_gb_user_id)
    text = (
        f"<b>Gelbooru User ID</b>\n\n"
        f"Current: <code>{config.GELBOORU_USER_ID or 'Not set'}</code>\n\n"
        f"Send your numeric Gelbooru User ID (found in Options → API):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_gb_user_id)
async def process_gb_uid(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("GELBOORU_USER_ID", val)
    await state.clear()
    await message.reply(f"Gelbooru User ID set to: <code>{val}</code>", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:gb:key")
async def cb_set_gb_key(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        return
    await state.set_state(SettingStates.waiting_for_gb_api_key)
    text = (
        f"<b>Gelbooru API Key</b>\n\n"
        f"Current: {mask_secret(config.GELBOORU_API_KEY)}\n\n"
        f"Send your Gelbooru API Key (found in Options → API):"
    )
    await callback.message.edit_text(text, reply_markup=get_back_cancel_kb(), parse_mode="HTML")
    await callback.answer()

@router.message(SettingStates.waiting_for_gb_api_key)
async def process_gb_key(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    config.update_env_setting("GELBOORU_API_KEY", val)
    await state.clear()
    await message.reply(f"Gelbooru API Key updated ({mask_secret(val)})", reply_markup=get_settings_main_kb(), parse_mode="HTML")

@router.callback_query(F.data == "set:gb:clear")
async def cb_set_gb_clear(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        return
    config.update_env_setting("GELBOORU_USER_ID", "")
    config.update_env_setting("GELBOORU_API_KEY", "")
    await callback.answer("Gelbooru credentials cleared", show_alert=True)
    await safe_edit_text(callback.message, get_settings_text(), reply_markup=get_settings_main_kb(), parse_mode="HTML")



