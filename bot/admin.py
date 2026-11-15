import math
from aiogram import Router, types, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile

import config
from blacklist import (
    get_blacklist_tags,
    add_to_blacklist,
    remove_from_blacklist,
    is_blacklisted,
)
from database import get_all_active_topics, get_recent_blacklisted

router = Router()

ITEMS_PER_PAGE = 8

class AdminStates(StatesGroup):
    waiting_for_add = State()
    waiting_for_search = State()

async def is_admin(user_id: int) -> bool:
    return bool(config.ADMIN_IDS and user_id in config.ADMIN_IDS)

def get_main_menu_kb() -> InlineKeyboardMarkup:
    total_tags = len(get_blacklist_tags())
    buttons = [
        [
            InlineKeyboardButton(text=f"Blacklist ({total_tags})", callback_data="admin:bl:page:0"),
            InlineKeyboardButton(text="Blacklist log", callback_data="admin:bl:log"),
        ],
        [
            InlineKeyboardButton(text="Topic stats", callback_data="admin:topics"),
            InlineKeyboardButton(text="Settings (.env)", callback_data="settings:main"),
        ],
        [
            InlineKeyboardButton(text="Close", callback_data="admin:close"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_blacklist_log_kb() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(text="Download log file", callback_data="admin:bl:log:dl"),
            InlineKeyboardButton(text="Refresh", callback_data="admin:bl:log"),
        ],
        [
            InlineKeyboardButton(text="Back to menu", callback_data="admin:menu"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def format_blacklisted_items(items: list[dict]) -> str:
    if not items:
        return "<b>Blacklist Filtering Log</b>\n\n<i>No blacklisted posts recorded yet.</i>"

    lines = ["<b>Blacklist Filtering Log (Recent):</b>\n"]
    for it in items:
        site = (it.get("site") or "").upper()
        rid = it.get("remote_id")
        surl = it.get("source_url") or ""
        reason = (it.get("error_msg") or "").replace("blacklisted by ", "")
        if not reason:
            _, btag = is_blacklisted(it.get("tags") or "")
            reason = btag or "blacklist"
        created = (it.get("created_at") or "").split(".")[0]

        link_html = f'<a href="{surl}">#{rid}</a>' if surl else f'#{rid}'
        topic_info = f" (Topic {it.get('tg_topic_id')})" if it.get("tg_topic_id") else ""
        lines.append(f"• <b>[{site}]</b> {link_html} — <code>{reason}</code>{topic_info}\n  <i>{created}</i>")

    return "\n".join(lines)

def get_tags_page_kb(page: int, tags: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    total_items = len(tags)
    total_pages = max(1, math.ceil(total_items / ITEMS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))

    start = page * ITEMS_PER_PAGE
    end = start + ITEMS_PER_PAGE
    current_page_tags = tags[start:end]

    keyboard = []
    # Two buttons per row for deleting: [tag] [Delete]
    for tag in current_page_tags:
        keyboard.append([
            InlineKeyboardButton(text=tag, callback_data="admin:noop"),
            InlineKeyboardButton(text="Delete", callback_data=f"admin:bl:del:{tag}:{page}")
        ])

    # Navigation row
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="Prev", callback_data=f"admin:bl:page:{page - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"{page + 1} / {total_pages}", callback_data="admin:noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Next", callback_data=f"admin:bl:page:{page + 1}"))
    keyboard.append(nav_row)

    # Actions row
    keyboard.append([
        InlineKeyboardButton(text="Add tags", callback_data="admin:bl:add"),
        InlineKeyboardButton(text="Search tag", callback_data="admin:bl:search"),
    ])
    keyboard.append([
        InlineKeyboardButton(text="Back to menu", callback_data="admin:menu")
    ])

    text = (
        f"<b>Blacklist Management</b>\n"
        f"Total blacklisted tags: <b>{total_items}</b>\n\n"
        f"<i>Click «Delete» next to a tag to remove it from the filter.</i>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=keyboard)

# ---------------- COMMANDS ----------------

@router.message(Command("admin"))
async def cmd_admin(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.reply("You do not have access to the admin panel")
        return

    await state.clear()
    text = (
        "<b>Booru Downloader Admin Panel</b>\n\n"
        "Manage the blacklist, add or remove unwanted tags, and view topic status"
    )
    await message.reply(text, reply_markup=get_main_menu_kb(), parse_mode="HTML")

@router.message(Command("bl_add"))
async def cmd_bl_add(message: types.Message):
    if not await is_admin(message.from_user.id):
        return

    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.reply("Usage: <code>/bl_add tag1, tag2, tag3</code>", parse_mode="HTML")
        return

    added = add_to_blacklist(args[1])
    if added:
        await message.reply(f"Successfully added to Blacklist ({len(added)}): <code>{', '.join(added)}</code>", parse_mode="HTML")
    else:
        await message.reply("All specified tags are already in the Blacklist", parse_mode="HTML")

@router.message(Command("bl_del"))
async def cmd_bl_del(message: types.Message):
    if not await is_admin(message.from_user.id):
        return

    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.reply("Usage: <code>/bl_del tag</code>", parse_mode="HTML")
        return

    target = args[1].strip().lower()
    removed = remove_from_blacklist(target)
    if removed:
        await message.reply(f"Tag <code>{target}</code> removed from Blacklist", parse_mode="HTML")
    else:
        await message.reply(f"Tag <code>{target}</code> not found in Blacklist", parse_mode="HTML")

@router.message(Command("bl_list"))
async def cmd_bl_list(message: types.Message):
    if not await is_admin(message.from_user.id):
        return

    tags = get_blacklist_tags()
    if not tags:
        await message.reply("Blacklist is empty")
        return

    tags_formatted = ", ".join(f"<code>{t}</code>" for t in tags)
    await message.reply(
        f"<b>Blacklist ({len(tags)} tags):</b>\n\n{tags_formatted}",
        parse_mode="HTML"
    )

@router.message(Command("bl_log"))
async def cmd_bl_log(message: types.Message):
    if not await is_admin(message.from_user.id):
        return

    args = (message.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].lower().strip() in ("dl", "file", "download"):
        if not config.BLACKLIST_LOG_PATH.exists() or config.BLACKLIST_LOG_PATH.stat().st_size == 0:
            await message.reply("Blacklist log is empty")
            return
        doc = FSInputFile(config.BLACKLIST_LOG_PATH, filename="blacklist.log")
        await message.reply_document(doc, caption="<b>Full Blacklist Log</b>", parse_mode="HTML")
        return

    items = await get_recent_blacklisted(12)
    text = format_blacklisted_items(items)
    await message.reply(
        text,
        reply_markup=get_blacklist_log_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True
    )

# ---------------- CALLBACKS ----------------

@router.callback_query(F.data == "admin:noop")
async def cb_noop(callback: types.CallbackQuery):
    await callback.answer()

@router.callback_query(F.data == "admin:menu")
async def cb_admin_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    await state.clear()
    text = (
        "<b>Booru Downloader Admin Panel</b>\n\n"
        "Select an option:"
    )
    await callback.message.edit_text(text, reply_markup=get_main_menu_kb(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "admin:close")
async def cb_admin_close(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.delete()

@router.callback_query(F.data.startswith("admin:bl:page:"))
async def cb_bl_page(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    await state.clear()
    page = int(callback.data.split(":")[-1])
    tags = get_blacklist_tags()
    text, kb = get_tags_page_kb(page, tags)
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "admin:bl:log")
async def cb_bl_log(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    await state.clear()
    items = await get_recent_blacklisted(12)
    text = format_blacklisted_items(items)
    await callback.message.edit_text(
        text,
        reply_markup=get_blacklist_log_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True
    )
    await callback.answer()

@router.callback_query(F.data == "admin:bl:log:dl")
async def cb_bl_log_dl(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    if not config.BLACKLIST_LOG_PATH.exists() or config.BLACKLIST_LOG_PATH.stat().st_size == 0:
        await callback.answer("Blacklist log is empty", show_alert=True)
        return

    await callback.answer()
    doc = FSInputFile(config.BLACKLIST_LOG_PATH, filename="blacklist.log")
    await callback.message.answer_document(doc, caption="<b>Full Blacklist Log</b>", parse_mode="HTML")

@router.callback_query(F.data.startswith("admin:bl:del:"))
async def cb_bl_del(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    parts = callback.data.split(":")
    tag_to_remove = parts[3]
    page = int(parts[4])

    removed = remove_from_blacklist(tag_to_remove)
    if removed:
        await callback.answer(f"Tag '{tag_to_remove}' deleted", show_alert=False)
    else:
        await callback.answer("Tag not found", show_alert=True)

    tags = get_blacklist_tags()
    text, kb = get_tags_page_kb(page, tags)
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@router.callback_query(F.data == "admin:bl:add")
async def cb_bl_add_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_add)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Cancel", callback_data="admin:bl:page:0")]
    ])
    await callback.message.edit_text(
        "<b>Add tags to Blacklist</b>\n\n"
        "Send one or more tags separated by space or comma.\n\n"
        "<i>Example:</i> <code>ugly_face, lowres, weird_tag</code>",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "admin:bl:search")
async def cb_bl_search_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_search)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Cancel", callback_data="admin:bl:page:0")]
    ])
    await callback.message.edit_text(
        "<b>Search Blacklist</b>\n\n"
        "Type a keyword or tag fragment to find in the blacklist:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "admin:topics")
async def cb_admin_topics(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("No access", show_alert=True)
        return

    active_topics = await get_all_active_topics()
    if not active_topics:
        text = "No active monitored topics"
    else:
        lines = [f"<b>Active topics ({len(active_topics)}):</b>\n"]
        for t in active_topics:
            state_str = "Paused" if t.is_paused else "Active"
            lines.append(f"• Topic <code>#{t.topic_id}</code>: <code>{t.site.upper()}</code> — <i>{t.tags}</i> ({state_str})")
        text = "\n".join(lines)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Back to menu", callback_data="admin:menu")]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

# ---------------- STATE HANDLERS ----------------

@router.message(StateFilter(AdminStates.waiting_for_add))
async def msg_bl_add_input(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return

    added = add_to_blacklist(message.text or "")
    await state.clear()

    if added:
        reply_text = (
            f"<b>Successfully added ({len(added)}):</b>\n"
            f"<code>{', '.join(added)}</code>"
        )
    else:
        reply_text = "The specified tags were already in the Blacklist"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Blacklist", callback_data="admin:bl:page:0"),
            InlineKeyboardButton(text="Back to menu", callback_data="admin:menu")
        ]
    ])
    await message.reply(reply_text, reply_markup=kb, parse_mode="HTML")

@router.message(StateFilter(AdminStates.waiting_for_search))
async def msg_bl_search_input(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return

    query = (message.text or "").strip().lower()
    await state.clear()

    all_tags = get_blacklist_tags()
    matched = [t for t in all_tags if query in t]

    if not matched:
        reply_text = f"Tags containing <code>{query}</code> were not found in Blacklist"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="Back to blacklist", callback_data="admin:bl:page:0"),
                InlineKeyboardButton(text="Menu", callback_data="admin:menu")
            ]
        ])
    else:
        reply_text = f"<b>Matching tags ({len(matched)}):</b>"
        keyboard = []
        for tag in matched[:10]:
            keyboard.append([
                InlineKeyboardButton(text=tag, callback_data="admin:noop"),
                InlineKeyboardButton(text="Delete", callback_data=f"admin:bl:del:{tag}:0")
            ])
        keyboard.append([
            InlineKeyboardButton(text="Back to blacklist", callback_data="admin:bl:page:0"),
            InlineKeyboardButton(text="Menu", callback_data="admin:menu")
        ])
        kb = InlineKeyboardMarkup(inline_keyboard=keyboard)

    await message.reply(reply_text, reply_markup=kb, parse_mode="HTML")
