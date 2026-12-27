import os
import re
import time
import uuid
import shutil
import asyncio
from aiohttp import web
from pyrogram import Client, filters, idle
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InputMediaPhoto,
)

from config import Config
from database import db
from helpers import (
    human_size,
    format_time,
    parse_timestamp,
    safe_filename,
    safe_edit,
    progress_callback,
    probe_video,
    prepare_telegram_thumb,
    convert_to_png_if_needed,
    upload_image_to_host,
    extract_youtube_id,
    fetch_youtube_thumbnail,
    generate_screenshot,
    build_grid_collage,
    generate_sample_clip,
    smart_merge_videos,
    run_cmd,
)

# Clean fresh download dir on boot
shutil.rmtree(Config.DOWNLOAD_DIR, ignore_errors=True)
os.makedirs(Config.DOWNLOAD_DIR, exist_ok=True)

BOT_START_TIME = time.time()
TASK_SEMAPHORE = asyncio.Semaphore(Config.MAX_CONCURRENT_TASKS)
ACTIVE_TASKS = 0

# Per-user in-memory state
USER_STATE: dict[int, dict] = {}
MEDIA_CACHE: dict[str, dict] = {}  # key -> {"chat_id": int, "msg_id": int, "name": str, "size": int}

app = Client(
    name="AllInOneProBot",
    api_id=Config.API_ID,
    api_hash=Config.API_HASH,
    bot_token=Config.BOT_TOKEN,
    in_memory=True,
    workers=8,
)


def is_authorized(user_id: int) -> bool:
    if not Config.ALLOWED_USERS:
        return True
    return user_id in Config.ALLOWED_USERS or user_id == Config.OWNER_ID


def is_video_message(msg: Message) -> bool:
    if msg.video:
        return True
    if msg.document:
        mime = (msg.document.mime_type or "").lower()
        name = (msg.document.file_name or "").lower()
        if mime.startswith("video/") or name.endswith(
            (".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".ts", ".m4v")
        ):
            return True
    return False


def is_image_message(msg: Message) -> bool:
    if msg.photo:
        return True
    if msg.sticker and not msg.sticker.is_animated and not msg.sticker.is_video:
        return True
    if msg.document:
        mime = (msg.document.mime_type or "").lower()
        name = (msg.document.file_name or "").lower()
        if mime.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
            return True
    return False


def get_media_meta(msg: Message) -> tuple[str, int, list]:
    if msg.video:
        name = msg.video.file_name or f"video_{msg.id}.mp4"
        return name, msg.video.file_size or 0, msg.video.thumbs or []
    if msg.document:
        name = msg.document.file_name or f"file_{msg.id}.mkv"
        return name, msg.document.file_size or 0, msg.document.thumbs or []
    if msg.animation:
        name = msg.animation.file_name or f"anim_{msg.id}.mp4"
        return name, msg.animation.file_size or 0, msg.animation.thumbs or []
    return f"media_{msg.id}", 0, []


def make_work_dir(user_id: int) -> str:
    path = os.path.join(Config.DOWNLOAD_DIR, f"{user_id}_{uuid.uuid4().hex[:8]}")
    os.makedirs(path, exist_ok=True)
    return path


async def get_settings_markup(user_id: int) -> InlineKeyboardMarkup:
    st = await db.get_settings(user_id)
    host_map = {
        "catbox": "Catbox.moe",
        "envs": "Envs.sh",
        "litterbox": "Litterbox (72h)",
        "imgbb": "ImgBB",
    }
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"🌐 Image Host: {host_map.get(st['img_host'], 'Catbox')}",
                callback_data="set|host",
            )
        ],
        [
            InlineKeyboardButton(
                f"📸 SS Output: {'🧩 Grid Collage' if st['ss_mode'] == 'grid' else '🖼️ Album'}",
                callback_data="set|ss_mode",
            )
        ],
        [
            InlineKeyboardButton(
                f"🕒 SS Timestamp: {'✅ ON' if st['ss_watermark'] else '❌ OFF'}",
                callback_data="set|ss_wm",
            )
        ],
        [
            InlineKeyboardButton(
                f"🎬 Sample Cut: {'⚡ Fast Copy' if st['sample_mode'] == 'fast' else '🎯 Accurate'}",
                callback_data="set|sample",
            )
        ],
        [
            InlineKeyboardButton(
                f"📤 Upload As: {'🎞️ Video' if st['upload_as'] == 'video' else '📁 Document'}",
                callback_data="set|upload_as",
            )
        ],
        [InlineKeyboardButton("❌ Close", callback_data="close")],
    ])


def video_action_markup(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📸 Screenshots", callback_data=f"vid|ss|{token}"),
            InlineKeyboardButton("🎬 Sample Clip", callback_data=f"vid|smp|{token}"),
        ],
        [
            InlineKeyboardButton("🖼️ Change Thumb", callback_data=f"vid|cth|{token}"),
            InlineKeyboardButton("🎨 Extract Thumb", callback_data=f"vid|eth|{token}"),
        ],
        [
            InlineKeyboardButton("🔗 Add to Merge Queue", callback_data=f"vid|mrg|{token}"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data="close")],
    ])


def merge_panel_text(state: dict) -> str:
    items = state.get("queue", [])
    out_name = state.get("out_name", "merged_output.mp4")
    total_size = sum(x["size"] for x in items)
    lines = [
        "🔗 **Video Merger Queue Mode**\n",
        "Ab ek-ek karke apne **Videos** bhejiye (Max 10 files).\n",
        f"📁 **Output Name:** `{out_name}`",
        f"📦 **Total Size:** `{human_size(total_size)}`\n",
        "**Queue List:**",
    ]
    if not items:
        lines.append("_Abhi koi video add nahi hua hai..._")
    else:
        for i, item in enumerate(items, 1):
            lines.append(f"`{i}.` {item['name']} (`{human_size(item['size'])}`)")
    return "\n".join(lines)


def merge_panel_markup(count: int) -> InlineKeyboardMarkup:
    rows = []
    if count >= 2:
        rows.append([InlineKeyboardButton(f"🚀 Start Merge ({count} Videos)", callback_data="mrg|start")])
    rows.append([
        InlineKeyboardButton("✏️ Rename Output", callback_data="mrg|rename"),
        InlineKeyboardButton("🗑️ Remove Last", callback_data="mrg|pop"),
    ])
    rows.append([
        InlineKeyboardButton("❌ Clear & Exit", callback_data="mrg|clear"),
    ])
    return InlineKeyboardMarkup(rows)


# ===================== COMMAND HANDLERS =====================

@app.on_message(filters.command("start") & filters.private)
async def cmd_start(client: Client, message: Message):
    if not is_authorized(message.from_user.id):
        return await message.reply("⛔ Aapko is bot ko use karne ki permission nahi hai.")

    text = (
        f"👋 **Namaste {message.from_user.first_name}!**\n\n"
        "Main ek **High-Advance All-in-One Media Bot** hoon. Bas koi bhi file ya link bhejo aur magic dekho:\n\n"
        "🖼️ **Image to URL** — Catbox, Envs, Litterbox, ImgBB\n"
        "🎨 **Thumbnail Extractor** — Video files & YouTube links se HD thumb\n"
        "📸 **Screenshot Generator** — Single / Multiple / HD Grid Collage + Timestamp\n"
        "🖌️ **Thumbnail Changer** — Bina re-encode kiye instant thumb & rename\n"
        "🎬 **Sample Generator** — Fast Copy / Accurate Clip (15s, 30s, 60s, Custom)\n"
        "🔗 **Video File Merge** — Smart Auto-Scale & Lossless Concat Merger\n\n"
        "**Useful Commands:**\n"
        "• /merge — Video Merge Mode start karein\n"
        "• /setthumb — Permanent default thumbnail set karein\n"
        "• /viewthumb | /delthumb — Saved thumbnail dekhein/hatayein\n"
        "• /settings — Bot preferences customize karein\n"
        "• /cancel — Active state cancel karein"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔗 Start Video Merge", callback_data="mrg|enter"),
            InlineKeyboardButton("⚙️ Settings", callback_data="open_settings"),
        ]
    ])
    await message.reply(text, reply_markup=kb)


@app.on_message(filters.command("help") & filters.private)
async def cmd_help(client: Client, message: Message):
    await cmd_start(client, message)


@app.on_message(filters.command("settings") & filters.private)
async def cmd_settings(client: Client, message: Message):
    if not is_authorized(message.from_user.id):
        return
    kb = await get_settings_markup(message.from_user.id)
    await message.reply("⚙️ **Bot Settings & Preferences**\nClick karke change karein:", reply_markup=kb)


@app.on_message(filters.command("setthumb") & filters.private)
async def cmd_setthumb(client: Client, message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return
    rep = message.reply_to_message
    if rep and rep.photo:
        await db.set_thumb(uid, rep.photo.file_id)
        return await message.reply("✅ **Default Thumbnail Save Ho Gaya!**")
    USER_STATE[uid] = {"mode": "await_default_thumb"}
    await message.reply("🖼️ Ab apni **Photo** bhejiye jise default thumbnail set karna hai. (/cancel se rokein)")


@app.on_message(filters.command("viewthumb") & filters.private)
async def cmd_viewthumb(client: Client, message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return
    fid = await db.get_thumb(uid)
    if not fid:
        return await message.reply("❌ Koi default thumbnail save nahi hai. Photo bhej kar set karein!")
    await message.reply_photo(fid, caption="🖼️ **Aapka Saved Default Thumbnail**")


@app.on_message(filters.command("delthumb") & filters.private)
async def cmd_delthumb(client: Client, message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return
    await db.set_thumb(uid, None)
    await message.reply("🗑️ **Default Thumbnail Delete Ho Gaya!**")


@app.on_message(filters.command("merge") & filters.private)
async def cmd_merge(client: Client, message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return
    USER_STATE[uid] = {"mode": "merge_queue", "queue": [], "out_name": "merged_output.mp4"}
    st = USER_STATE[uid]
    await message.reply(merge_panel_text(st), reply_markup=merge_panel_markup(0))


@app.on_message(filters.command("cancel") & filters.private)
async def cmd_cancel(client: Client, message: Message):
    USER_STATE.pop(message.from_user.id, None)
    await message.reply("✅ Active mode/state cancel kar diya gaya hai.")


@app.on_message(filters.command("stats") & filters.private)
async def cmd_stats(client: Client, message: Message):
    if not is_authorized(message.from_user.id):
        return
    total, used, free = shutil.disk_usage(".")
    uptime = format_time(time.time() - BOT_START_TIME)
    await message.reply(
        f"📊 **Server & Bot Status**\n\n"
        f"⏱️ **Uptime:** `{uptime}`\n"
        f"⚙️ **Active Tasks:** `{ACTIVE_TASKS}/{Config.MAX_CONCURRENT_TASKS}`\n"
        f"💾 **Disk Free:** `{human_size(free)}` / `{human_size(total)}`\n"
        f"🗄️ **Database:** `{'MongoDB' if db.use_mongo else 'Local JSON'}`"
    )


# ===================== MEDIA & TEXT HANDLERS =====================

@app.on_message(filters.private & ~filters.regex(r"^/"))
async def handle_incoming(client: Client, message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return

    state = USER_STATE.get(uid)

    # 1. Handle interactive state inputs
    if state:
        mode = state.get("mode")

        if mode == "await_default_thumb" and is_image_message(message):
            if message.photo:
                await db.set_thumb(uid, message.photo.file_id)
                USER_STATE.pop(uid, None)
                return await message.reply("✅ **Default Thumbnail Save Ho Gaya!**")
            return await message.reply("⚠️ Kripya compressed Photo ke roop mein image bhejein.")

        if mode == "await_custom_thumb" and is_image_message(message):
            token = state["token"]
            USER_STATE.pop(uid, None)
            await process_change_thumbnail(client, message, token, custom_thumb_msg=message)
            return

        if mode == "await_rename_vid" and message.text:
            token = state["token"]
            new_name = safe_filename(message.text.strip())
            if "." not in new_name:
                new_name += ".mp4"
            USER_STATE.pop(uid, None)
            await process_change_thumbnail(client, message, token, new_filename=new_name)
            return

        if mode == "await_ss_time" and message.text:
            ts = parse_timestamp(message.text)
            if ts is None:
                return await message.reply("⚠️ Sahi format bhejein, jaise `01:25` ya `45` (seconds).")
            token = state["token"]
            USER_STATE.pop(uid, None)
            await process_screenshots(client, message, token, count=1, custom_ts=ts)
            return

        if mode == "await_ss_count" and message.text:
            if not message.text.strip().isdigit() or not (1 <= int(message.text.strip()) <= 20):
                return await message.reply("⚠️ 1 se 20 ke beech koi number bhejein (e.g. `8`).")
            cnt = int(message.text.strip())
            token = state["token"]
            USER_STATE.pop(uid, None)
            await process_screenshots(client, message, token, count=cnt)
            return

        if mode == "await_sample_custom" and message.text:
            parts = message.text.strip().split()
            if len(parts) != 2:
                return await message.reply("⚠️ Format: `START DURATION`, jaise `01:30 25` (01:30 se 25 sec).")
            start_s = parse_timestamp(parts[0])
            dur_s = parse_timestamp(parts[1])
            if start_s is None or dur_s is None or dur_s <= 0 or dur_s > 300:
                return await message.reply("⚠️ Sahi Start aur Duration (1-300s) bhejein. e.g. `01:30 25`")
            token = state["token"]
            USER_STATE.pop(uid, None)
            await process_sample(client, message, token, duration_sec=dur_s, custom_start=start_s)
            return

        if mode == "await_merge_rename" and message.text:
            new_name = safe_filename(message.text.strip())
            if not new_name.lower().endswith((".mp4", ".mkv")):
                new_name += ".mp4"
            state["mode"] = "merge_queue"
            state["out_name"] = new_name
            return await message.reply(
                merge_panel_text(state),
                reply_markup=merge_panel_markup(len(state["queue"])),
            )

        if mode == "merge_queue" and is_video_message(message):
            queue = state["queue"]
            if len(queue) >= Config.MAX_MERGE_FILES:
                return await message.reply(f"⚠️ Max {Config.MAX_MERGE_FILES} videos allowed hain! Ab Merge start karein.")
            name, size, _ = get_media_meta(message)
            queue.append({
                "chat_id": message.chat.id,
                "msg_id": message.id,
                "name": name,
                "size": size,
            })
            return await message.reply(
                merge_panel_text(state),
                reply_markup=merge_panel_markup(len(queue)),
            )

    # 2. Check YouTube Link -> Instant HD Thumbnail Extractor
    if message.text:
        yt_id = extract_youtube_id(message.text)
        if yt_id:
            status = await message.reply("🔍 **YouTube HD Thumbnail fetch ho raha hai...**")
            wdir = make_work_dir(uid)
            try:
                out_jpg = os.path.join(wdir, f"{yt_id}.jpg")
                ok = await fetch_youtube_thumbnail(yt_id, out_jpg)
                if not ok:
                    return await safe_edit(status, "❌ Is YouTube video ka thumbnail nahi mil paya.")
                await message.reply_photo(out_jpg, caption=f"🎨 **YouTube Thumbnail**\n🆔 `{yt_id}`")
                await message.reply_document(out_jpg, caption="📄 Uncompressed Original Quality")
                await status.delete()
            finally:
                shutil.rmtree(wdir, ignore_errors=True)
            return

    # 3. Handle Image / Photo / Animation -> Image to URL OR Save Thumb
    if is_image_message(message) or message.animation:
        token = uuid.uuid4().hex[:10]
        MEDIA_CACHE[token] = {"chat_id": message.chat.id, "msg_id": message.id, "user_id": uid}
        buttons = [
            [
                InlineKeyboardButton("🌐 Catbox (Permanent)", callback_data=f"img|catbox|{token}"),
                InlineKeyboardButton("⚡ Envs.sh", callback_data=f"img|envs|{token}"),
            ],
            [
                InlineKeyboardButton("⏳ Litterbox (72h)", callback_data=f"img|litterbox|{token}"),
            ],
        ]
        if Config.IMGBB_API_KEY:
            buttons[1].append(InlineKeyboardButton("🖼️ ImgBB", callback_data=f"img|imgbb|{token}"))
        if message.photo:
            buttons.append([InlineKeyboardButton("📌 Set as Default Video Thumb", callback_data=f"setdef|{token}")])
        buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="close")])

        return await message.reply(
            "🖼️ **Image / Media Detected!**\nNeeche se choose karein kya karna hai:",
            reply_markup=InlineKeyboardMarkup(buttons),
            quote=True,
        )

    # 4. Handle Video / Video Document -> All-in-One Action Menu
    if is_video_message(message):
        name, size, _ = get_media_meta(message)
        if size > Config.MAX_TG_SIZE:
            return await message.reply("❌ File size 2 GB se zyada hai.")
        token = uuid.uuid4().hex[:10]
        MEDIA_CACHE[token] = {
            "chat_id": message.chat.id,
            "msg_id": message.id,
            "user_id": uid,
            "name": name,
            "size": size,
        }
        return await message.reply(
            f"🎬 **Video Ready!**\n"
            f"📄 **File:** `{name}`\n"
            f"📦 **Size:** `{human_size(size)}`\n\n"
            "Kya perform karna chahte hain?",
            reply_markup=video_action_markup(token),
            quote=True,
        )


# ===================== CALLBACK HANDLERS =====================

@app.on_callback_query()
async def handle_callbacks(client: Client, cb: CallbackQuery):
    uid = cb.from_user.id
    if not is_authorized(uid):
        return await cb.answer("⛔ Unauthorized!", show_alert=True)

    data = cb.data
    if data == "close":
        await cb.message.delete()
        return

    if data == "open_settings":
        kb = await get_settings_markup(uid)
        await cb.message.edit_text("⚙️ **Bot Settings & Preferences**\nClick karke change karein:", reply_markup=kb)
        return

    # --- Settings Toggles ---
    if data.startswith("set|"):
        key = data.split("|")[1]
        st = await db.get_settings(uid)
        if key == "host":
            hosts = ["catbox", "envs", "litterbox"] + (["imgbb"] if Config.IMGBB_API_KEY else [])
            nxt = hosts[(hosts.index(st["img_host"]) + 1) % len(hosts)] if st["img_host"] in hosts else "catbox"
            await db.update_setting(uid, "img_host", nxt)
        elif key == "ss_mode":
            await db.update_setting(uid, "ss_mode", "grid" if st["ss_mode"] == "album" else "album")
        elif key == "ss_wm":
            await db.update_setting(uid, "ss_watermark", not st["ss_watermark"])
        elif key == "sample":
            await db.update_setting(uid, "sample_mode", "accurate" if st["sample_mode"] == "fast" else "fast")
        elif key == "upload_as":
            await db.update_setting(uid, "upload_as", "document" if st["upload_as"] == "video" else "video")
        kb = await get_settings_markup(uid)
        await cb.message.edit_reply_markup(kb)
        await cb.answer("✅ Updated!")
        return

    # --- Set Default Thumb from Photo Menu ---
    if data.startswith("setdef|"):
        token = data.split("|")[1]
        meta = MEDIA_CACHE.get(token)
        if not meta:
            return await cb.answer("❌ Expired! Photo dobara bhejein.", show_alert=True)
        src_msg = await client.get_messages(meta["chat_id"], meta["msg_id"])
        if src_msg and src_msg.photo:
            await db.set_thumb(uid, src_msg.photo.file_id)
            await cb.message.edit_text("✅ **Default Video Thumbnail Save Ho Gaya!**")
        else:
            await cb.answer("⚠️ Sirf compressed photo hi save ho sakti hai.", show_alert=True)
        return

    # --- Image to URL ---
    if data.startswith("img|"):
        _, host, token = data.split("|")
        await cb.answer()
        await process_image_to_url(client, cb.message, token, host)
        return

    # --- Video Sub-Menus ---
    if data.startswith("vid|"):
        _, action, token = data.split("|")
        meta = MEDIA_CACHE.get(token)
        if not meta:
            return await cb.answer("❌ Session expired! Video dobara bhejein.", show_alert=True)

        if action == "back":
            await cb.message.edit_text(
                f"🎬 **Video Ready!**\n📄 **File:** `{meta['name']}`\n📦 **Size:** `{human_size(meta['size'])}`",
                reply_markup=video_action_markup(token),
            )
            return

        if action == "ss":
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("1️⃣ Single (Custom Time)", callback_data=f"ss|1c|{token}"),
                    InlineKeyboardButton("1️⃣ Single (Middle)", callback_data=f"ss|1m|{token}"),
                ],
                [
                    InlineKeyboardButton("4️⃣ 4 Shots", callback_data=f"ss|4|{token}"),
                    InlineKeyboardButton("6️⃣ 6 Shots", callback_data=f"ss|6|{token}"),
                ],
                [
                    InlineKeyboardButton("9️⃣ 9 Shots", callback_data=f"ss|9|{token}"),
                    InlineKeyboardButton("🔢 Custom Count", callback_data=f"ss|cc|{token}"),
                ],
                [InlineKeyboardButton("🔙 Back", callback_data=f"vid|back|{token}")],
            ])
            await cb.message.edit_text("📸 **Screenshot Generator**\nKitne screenshots chahiye?", reply_markup=kb)
            return

        if action == "smp":
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("⏱️ 15 Sec", callback_data=f"smp|15|{token}"),
                    InlineKeyboardButton("⏱️ 30 Sec", callback_data=f"smp|30|{token}"),
                    InlineKeyboardButton("⏱️ 60 Sec", callback_data=f"smp|60|{token}"),
                ],
                [InlineKeyboardButton("🎯 Custom (Start + Dur)", callback_data=f"smp|cus|{token}")],
                [InlineKeyboardButton("🔙 Back", callback_data=f"vid|back|{token}")],
            ])
            await cb.message.edit_text("🎬 **Sample Video Generator**\nClip duration chunein:", reply_markup=kb)
            return

        if action == "cth":
            saved = await db.get_thumb(uid)
            rows = []
            if saved:
                rows.append([InlineKeyboardButton("✅ Use Saved Default Thumb", callback_data=f"cth|saved|{token}")])
            rows.append([InlineKeyboardButton("🖼️ Upload New Thumb Photo", callback_data=f"cth|new|{token}")])
            rows.append([InlineKeyboardButton("✏️ Rename + Saved/Auto Thumb", callback_data=f"cth|ren|{token}")])
            rows.append([InlineKeyboardButton("🔙 Back", callback_data=f"vid|back|{token}")])
            await cb.message.edit_text(
                "🖼️ **Thumbnail Changer**\nOption select karein:",
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return

        if action == "eth":
            await cb.answer()
            await process_extract_thumbnail(client, cb.message, token)
            return

        if action == "mrg":
            st = USER_STATE.get(uid)
            if not st or st.get("mode") != "merge_queue":
                USER_STATE[uid] = {"mode": "merge_queue", "queue": [], "out_name": "merged_output.mp4"}
                st = USER_STATE[uid]
            if len(st["queue"]) >= Config.MAX_MERGE_FILES:
                return await cb.answer(f"Max {Config.MAX_MERGE_FILES} files allowed!", show_alert=True)
            st["queue"].append({
                "chat_id": meta["chat_id"],
                "msg_id": meta["msg_id"],
                "name": meta["name"],
                "size": meta["size"],
            })
            await cb.message.edit_text(
                merge_panel_text(st),
                reply_markup=merge_panel_markup(len(st["queue"])),
            )
            return

    # --- Screenshot Actions ---
    if data.startswith("ss|"):
        _, opt, token = data.split("|")
        if opt == "1c":
            USER_STATE[uid] = {"mode": "await_ss_time", "token": token}
            await cb.message.edit_text("🕒 Timestamp bhejein (jaise `01:45` ya `105` seconds):")
            return
        if opt == "cc":
            USER_STATE[uid] = {"mode": "await_ss_count", "token": token}
            await cb.message.edit_text("🔢 Kitne screenshots chahiye? `1` se `20` ke beech number bhejein:")
            return
        await cb.answer()
        count = 1 if opt == "1m" else int(opt)
        await process_screenshots(client, cb.message, token, count=count)
        return

    # --- Sample Actions ---
    if data.startswith("smp|"):
        _, opt, token = data.split("|")
        if opt == "cus":
            USER_STATE[uid] = {"mode": "await_sample_custom", "token": token}
            await cb.message.edit_text("🎯 Start time aur duration bhejein:\nExample: `02:15 30` (2m15s se 30 sec)")
            return
        await cb.answer()
        await process_sample(client, cb.message, token, duration_sec=float(opt))
        return

    # --- Thumbnail Changer Actions ---
    if data.startswith("cth|"):
        _, opt, token = data.split("|")
        if opt == "new":
            USER_STATE[uid] = {"mode": "await_custom_thumb", "token": token}
            await cb.message.edit_text("🖼️ Nayi **Thumbnail Photo** bhejiye:")
            return
        if opt == "ren":
            USER_STATE[uid] = {"mode": "await_rename_vid", "token": token}
            await cb.message.edit_text("✏️ Video ka naya **Filename** bhejiye (e.g. `Movie_HD.mp4`):")
            return
        if opt == "saved":
            await cb.answer()
            await process_change_thumbnail(client, cb.message, token)
            return

    # --- Merge Queue Actions ---
    if data.startswith("mrg|"):
        action = data.split("|")[1]
        if action == "enter":
            USER_STATE[uid] = {"mode": "merge_queue", "queue": [], "out_name": "merged_output.mp4"}
            st = USER_STATE[uid]
            await cb.message.edit_text(merge_panel_text(st), reply_markup=merge_panel_markup(0))
            return

        st = USER_STATE.get(uid)
        if not st or st.get("mode") != "merge_queue":
            return await cb.answer("❌ Merge queue empty/expired hai. /merge dabayein.", show_alert=True)

        if action == "clear":
            USER_STATE.pop(uid, None)
            await cb.message.edit_text("🗑️ **Merge Queue Clear & Closed!**")
            return

        if action == "pop":
            if st["queue"]:
                st["queue"].pop()
            await cb.message.edit_text(
                merge_panel_text(st),
                reply_markup=merge_panel_markup(len(st["queue"])),
            )
            return

        if action == "rename":
            st["mode"] = "await_merge_rename"
            await cb.message.edit_text("✏️ Merged video ka naya filename bhejein (e.g. `Final_Video.mp4`):")
            return

        if action == "start":
            if len(st["queue"]) < 2:
                return await cb.answer("⚠️ Kam se kam 2 videos add karein!", show_alert=True)
            queue_copy = list(st["queue"])
            out_name = st.get("out_name", "merged_output.mp4")
            USER_STATE.pop(uid, None)
            await cb.answer()
            await process_merge_videos(client, cb.message, uid, queue_copy, out_name)
            return


# ===================== CORE PROCESSING ENGINES =====================

async def process_image_to_url(client: Client, status_msg: Message, token: str, host: str):
    global ACTIVE_TASKS
    meta = MEDIA_CACHE.get(token)
    if not meta:
        return await safe_edit(status_msg, "❌ Session expired! Image dobara bhejein.")

    await safe_edit(status_msg, "⏳ **Queue mein hai...**")
    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(meta["user_id"])
        try:
            await safe_edit(status_msg, "📥 **Image download ho rahi hai...**")
            src = await client.get_messages(meta["chat_id"], meta["msg_id"])
            raw_path = await client.download_media(src, file_name=os.path.join(wdir, "upload"))
            final_path = convert_to_png_if_needed(raw_path, wdir)
            fsize = os.path.getsize(final_path)

            await safe_edit(status_msg, f"☁️ **{host.upper()} par upload ho raha hai...**")
            ok, res = await upload_image_to_host(final_path, host)
            if not ok:
                return await safe_edit(status_msg, f"❌ **Upload Failed:** `{res}`")

            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Open URL", url=res)]])
            await safe_edit(
                status_msg,
                f"✅ **Image Uploaded Successfully!**\n\n"
                f"🌐 **Host:** `{host.upper()}`\n"
                f"📦 **Size:** `{human_size(fsize)}`\n"
                f"🔗 **Direct URL:**\n`{res}`\n\n"
                f"📋 **Markdown:**\n`![image]({res})`",
                reply_markup=kb,
            )
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


async def process_extract_thumbnail(client: Client, status_msg: Message, token: str):
    global ACTIVE_TASKS
    meta = MEDIA_CACHE.get(token)
    if not meta:
        return await safe_edit(status_msg, "❌ Session expired!")

    uid = meta["user_id"]
    await safe_edit(status_msg, "⏳ **Thumbnail check kiya ja raha hai...**")
    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(uid)
        try:
            src = await client.get_messages(meta["chat_id"], meta["msg_id"])
            name, _, thumbs = get_media_meta(src)
            out_thumb = os.path.join(wdir, f"{os.path.splitext(name)[0]}_thumb.jpg")

            # Fast path: Telegram stored thumbnail
            if thumbs:
                await safe_edit(status_msg, "⚡ **Instant Thumbnail extract ho raha hai...**")
                await client.download_media(thumbs[-1].file_id, file_name=out_thumb)
                if os.path.exists(out_thumb) and os.path.getsize(out_thumb) > 0:
                    await status_msg.reply_photo(out_thumb, caption=f"🎨 **Extracted Thumbnail**\n📄 `{name}`")
                    await status_msg.reply_document(out_thumb, caption="📄 Original File")
                    await status_msg.delete()
                    return

            # Deep path: Download video and extract embedded cover or frame
            state = {"last": 0.0}
            t0 = time.time()
            vpath = await client.download_media(
                src,
                file_name=os.path.join(wdir, safe_filename(name)),
                progress=progress_callback,
                progress_args=(status_msg, t0, "📥 Video Downloading...", state),
            )
            await safe_edit(status_msg, "🎞️ **FFmpeg se HD Thumbnail nikala ja raha hai...**")
            info = await probe_video(vpath)
            extracted = False

            if info["attached_pic_idx"] is not None:
                rc, _, _ = await run_cmd([
                    "ffmpeg", "-y", "-i", vpath,
                    "-map", f"0:{info['attached_pic_idx']}",
                    "-vframes", "1", out_thumb,
                ])
                extracted = rc == 0 and os.path.exists(out_thumb)

            if not extracted:
                ts = max(1.0, info["duration"] * 0.15)
                extracted = await generate_screenshot(vpath, ts, out_thumb, watermark=False)

            if not extracted:
                return await safe_edit(status_msg, "❌ Is video se thumbnail extract nahi ho paya.")

            await status_msg.reply_photo(out_thumb, caption=f"🎨 **HD Extracted Thumbnail**\n📄 `{name}`")
            await status_msg.reply_document(out_thumb, caption="📄 Uncompressed Quality")
            await status_msg.delete()
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


async def process_screenshots(
    client: Client,
    status_msg: Message,
    token: str,
    count: int = 4,
    custom_ts: float | None = None,
):
    global ACTIVE_TASKS
    meta = MEDIA_CACHE.get(token)
    if not meta:
        return await safe_edit(status_msg, "❌ Session expired!")

    uid = meta["user_id"]
    settings = await db.get_settings(uid)

    if status_msg.chat.id == uid and not status_msg.from_user.is_bot:
        status_msg = await status_msg.reply("⏳ **Queue mein hai...**")
    else:
        await safe_edit(status_msg, "⏳ **Queue mein hai...**")

    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(uid)
        try:
            src = await client.get_messages(meta["chat_id"], meta["msg_id"])
            name, _, _ = get_media_meta(src)
            state = {"last": 0.0}
            vpath = await client.download_media(
                src,
                file_name=os.path.join(wdir, safe_filename(name)),
                progress=progress_callback,
                progress_args=(status_msg, time.time(), "📥 Downloading Video...", state),
            )

            await safe_edit(status_msg, f"📸 **Generating {count} Screenshot(s)...**")
            info = await probe_video(vpath)
            dur = max(2.0, info["duration"])

            if custom_ts is not None:
                timestamps = [min(custom_ts, max(0.0, dur - 0.5))]
            elif count == 1:
                timestamps = [dur * 0.5]
            else:
                step = dur / (count + 1)
                timestamps = [step * (i + 1) for i in range(count)]

            shots = []
            for idx, ts in enumerate(timestamps, 1):
                out_jpg = os.path.join(wdir, f"shot_{idx:02d}.jpg")
                ok = await generate_screenshot(
                    vpath, ts, out_jpg, watermark=settings["ss_watermark"]
                )
                if ok:
                    shots.append((out_jpg, ts))

            if not shots:
                return await safe_edit(status_msg, "❌ Screenshots generate nahi ho paye.")

            await safe_edit(status_msg, "📤 **Screenshots upload ho rahe hain...**")

            if count > 1 and settings["ss_mode"] == "grid":
                grid_path = os.path.join(wdir, "grid_collage.jpg")
                build_grid_collage([s[0] for s in shots], grid_path, name, info)
                await status_msg.reply_photo(
                    grid_path,
                    caption=f"🧩 **Grid Collage ({len(shots)} Shots)**\n📄 `{name}`",
                )
                await status_msg.reply_document(grid_path, caption="📄 HD Uncompressed Grid")
            elif len(shots) == 1:
                p, ts = shots[0]
                await status_msg.reply_photo(
                    p,
                    caption=f"📸 **Screenshot at `{format_time(ts)}`**\n📄 `{name}`",
                )
            else:
                # Telegram allows max 10 items per media group
                for i in range(0, len(shots), 10):
                    chunk = shots[i : i + 10]
                    media = [
                        InputMediaPhoto(
                            media=p,
                            caption=(
                                f"📸 **Screenshots ({len(shots)})** — `{name}`"
                                if idx == 0 and i == 0
                                else f"🕒 `{format_time(ts)}`"
                            ),
                        )
                        for idx, (p, ts) in enumerate(chunk)
                    ]
                    await client.send_media_group(status_msg.chat.id, media)

            await status_msg.delete()
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


async def process_change_thumbnail(
    client: Client,
    status_msg: Message,
    token: str,
    custom_thumb_msg: Message | None = None,
    new_filename: str | None = None,
):
    global ACTIVE_TASKS
    meta = MEDIA_CACHE.get(token)
    if not meta:
        return await safe_edit(status_msg, "❌ Session expired!")

    uid = meta["user_id"]
    settings = await db.get_settings(uid)

    if status_msg.chat.id == uid and not status_msg.from_user.is_bot:
        status_msg = await status_msg.reply("⏳ **Queue mein hai...**")
    else:
        await safe_edit(status_msg, "⏳ **Queue mein hai...**")

    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(uid)
        try:
            src = await client.get_messages(meta["chat_id"], meta["msg_id"])
            orig_name, _, orig_thumbs = get_media_meta(src)
            final_name = new_filename or orig_name

            # 1. Prepare thumbnail
            thumb_jpg = None
            raw_thumb_path = os.path.join(wdir, "raw_thumb")
            if custom_thumb_msg:
                dl_t = await client.download_media(custom_thumb_msg, file_name=raw_thumb_path)
                thumb_jpg = prepare_telegram_thumb(dl_t, os.path.join(wdir, "tg_thumb.jpg"))
            else:
                saved_fid = await db.get_thumb(uid)
                if saved_fid:
                    dl_t = await client.download_media(saved_fid, file_name=raw_thumb_path)
                    thumb_jpg = prepare_telegram_thumb(dl_t, os.path.join(wdir, "tg_thumb.jpg"))
                elif orig_thumbs:
                    dl_t = await client.download_media(orig_thumbs[-1].file_id, file_name=raw_thumb_path)
                    thumb_jpg = prepare_telegram_thumb(dl_t, os.path.join(wdir, "tg_thumb.jpg"))

            # 2. Download video
            state = {"last": 0.0}
            vpath = await client.download_media(
                src,
                file_name=os.path.join(wdir, safe_filename(final_name)),
                progress=progress_callback,
                progress_args=(status_msg, time.time(), "📥 Downloading Video...", state),
            )
            info = await probe_video(vpath)

            if not thumb_jpg:
                auto_shot = os.path.join(wdir, "auto_shot.jpg")
                if await generate_screenshot(vpath, max(1.0, info["duration"] * 0.2), auto_shot, False):
                    thumb_jpg = prepare_telegram_thumb(auto_shot, os.path.join(wdir, "tg_thumb.jpg"))

            # 3. Re-upload with new thumbnail
            up_state = {"last": 0.0}
            up_t0 = time.time()
            cap = f"🎬 `{final_name}`\n📦 `{human_size(os.path.getsize(vpath))}`"

            if settings["upload_as"] == "document":
                await client.send_document(
                    status_msg.chat.id,
                    document=vpath,
                    thumb=thumb_jpg,
                    file_name=final_name,
                    caption=cap,
                    force_document=True,
                    progress=progress_callback,
                    progress_args=(status_msg, up_t0, "📤 Uploading Document...", up_state),
                )
            else:
                await client.send_video(
                    status_msg.chat.id,
                    video=vpath,
                    thumb=thumb_jpg,
                    duration=int(info["duration"]),
                    width=info["width"],
                    height=info["height"],
                    file_name=final_name,
                    caption=cap,
                    supports_streaming=True,
                    progress=progress_callback,
                    progress_args=(status_msg, up_t0, "📤 Uploading Video...", up_state),
                )
            await status_msg.delete()
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


async def process_sample(
    client: Client,
    status_msg: Message,
    token: str,
    duration_sec: float = 30.0,
    custom_start: float | None = None,
):
    global ACTIVE_TASKS
    meta = MEDIA_CACHE.get(token)
    if not meta:
        return await safe_edit(status_msg, "❌ Session expired!")

    uid = meta["user_id"]
    settings = await db.get_settings(uid)

    if status_msg.chat.id == uid and not status_msg.from_user.is_bot:
        status_msg = await status_msg.reply("⏳ **Queue mein hai...**")
    else:
        await safe_edit(status_msg, "⏳ **Queue mein hai...**")

    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(uid)
        try:
            src = await client.get_messages(meta["chat_id"], meta["msg_id"])
            name, _, _ = get_media_meta(src)
            state = {"last": 0.0}
            vpath = await client.download_media(
                src,
                file_name=os.path.join(wdir, safe_filename(name)),
                progress=progress_callback,
                progress_args=(status_msg, time.time(), "📥 Downloading Video...", state),
            )
            info = await probe_video(vpath)
            total_dur = max(1.0, info["duration"])

            start_s = custom_start if custom_start is not None else min(total_dur * 0.25, max(0.0, total_dur - duration_sec))
            clip_dur = min(duration_sec, max(1.0, total_dur - start_s))
            out_sample = os.path.join(wdir, f"Sample_{os.path.splitext(safe_filename(name))[0]}.mp4")

            fast = settings["sample_mode"] == "fast"
            await safe_edit(
                status_msg,
                f"✂️ **Sample Cut ho raha hai ({'⚡ Fast' if fast else '🎯 Accurate'})...**",
            )
            ok = await generate_sample_clip(vpath, start_s, clip_dur, out_sample, fast_mode=fast)
            if not ok and fast:
                await safe_edit(status_msg, "🔄 **Fast cut failed, Accurate mode try kar raha hoon...**")
                ok = await generate_sample_clip(vpath, start_s, clip_dur, out_sample, fast_mode=False)

            if not ok:
                return await safe_edit(status_msg, "❌ Sample video generate nahi ho paya.")

            s_info = await probe_video(out_sample)
            thumb_jpg = None
            saved_fid = await db.get_thumb(uid)
            if saved_fid:
                dl_t = await client.download_media(saved_fid, file_name=os.path.join(wdir, "raw_t"))
                thumb_jpg = prepare_telegram_thumb(dl_t, os.path.join(wdir, "tg_thumb.jpg"))
            else:
                shot = os.path.join(wdir, "s_shot.jpg")
                if await generate_screenshot(out_sample, min(2.0, s_info["duration"] * 0.3), shot, False):
                    thumb_jpg = prepare_telegram_thumb(shot, os.path.join(wdir, "tg_thumb.jpg"))

            up_state = {"last": 0.0}
            await client.send_video(
                status_msg.chat.id,
                video=out_sample,
                thumb=thumb_jpg,
                duration=int(s_info["duration"]),
                width=s_info["width"],
                height=s_info["height"],
                caption=(
                    f"🎬 **Sample Clip ({int(clip_dur)}s)**\n"
                    f"📍 **From:** `{format_time(start_s)}`\n"
                    f"📦 **Size:** `{human_size(os.path.getsize(out_sample))}`"
                ),
                supports_streaming=True,
                progress=progress_callback,
                progress_args=(status_msg, time.time(), "📤 Uploading Sample...", up_state),
            )
            await status_msg.delete()
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


async def process_merge_videos(
    client: Client,
    status_msg: Message,
    uid: int,
    queue: list[dict],
    out_name: str,
):
    global ACTIVE_TASKS
    settings = await db.get_settings(uid)
    await safe_edit(status_msg, f"⏳ **Merge Task Queue mein hai ({len(queue)} Videos)...**")

    async with TASK_SEMAPHORE:
        ACTIVE_TASKS += 1
        wdir = make_work_dir(uid)
        try:
            downloaded_paths = []
            for idx, item in enumerate(queue, 1):
                src = await client.get_messages(item["chat_id"], item["msg_id"])
                state = {"last": 0.0}
                ext = os.path.splitext(item["name"])[1] or ".mp4"
                fpath = os.path.join(wdir, f"part_{idx:02d}{ext}")
                dl = await client.download_media(
                    src,
                    file_name=fpath,
                    progress=progress_callback,
                    progress_args=(
                        status_msg,
                        time.time(),
                        f"📥 Downloading Part {idx}/{len(queue)}...",
                        state,
                    ),
                )
                downloaded_paths.append(dl)

            await safe_edit(
                status_msg,
                f"🔗 **{len(downloaded_paths)} Videos Merge ho rahe hain...**\n_(Thoda samay lag sakta hai)_",
            )
            out_path = os.path.join(wdir, safe_filename(out_name))
            ok, mode_info = await smart_merge_videos(downloaded_paths, out_path, wdir)
            if not ok:
                return await safe_edit(status_msg, f"❌ **Merge Failed:**\n`{mode_info}`")

            m_info = await probe_video(out_path)
            thumb_jpg = None
            saved_fid = await db.get_thumb(uid)
            if saved_fid:
                dl_t = await client.download_media(saved_fid, file_name=os.path.join(wdir, "raw_t"))
                thumb_jpg = prepare_telegram_thumb(dl_t, os.path.join(wdir, "tg_thumb.jpg"))
            else:
                shot = os.path.join(wdir, "m_shot.jpg")
                if await generate_screenshot(out_path, max(1.0, m_info["duration"] * 0.15), shot, False):
                    thumb_jpg = prepare_telegram_thumb(shot, os.path.join(wdir, "tg_thumb.jpg"))

            up_state = {"last": 0.0}
            fsize = os.path.getsize(out_path)
            cap = (
                f"✅ **Merge Complete!**\n"
                f"📄 **File:** `{out_name}`\n"
                f"⚙️ **Method:** {mode_info}\n"
                f"⏱️ **Duration:** `{format_time(m_info['duration'])}`\n"
                f"📦 **Size:** `{human_size(fsize)}`"
            )

            if settings["upload_as"] == "document":
                await client.send_document(
                    status_msg.chat.id,
                    document=out_path,
                    thumb=thumb_jpg,
                    file_name=out_name,
                    caption=cap,
                    force_document=True,
                    progress=progress_callback,
                    progress_args=(status_msg, time.time(), "📤 Uploading Merged File...", up_state),
                )
            else:
                await client.send_video(
                    status_msg.chat.id,
                    video=out_path,
                    thumb=thumb_jpg,
                    duration=int(m_info["duration"]),
                    width=m_info["width"],
                    height=m_info["height"],
                    file_name=out_name,
                    caption=cap,
                    supports_streaming=True,
                    progress=progress_callback,
                    progress_args=(status_msg, time.time(), "📤 Uploading Merged Video...", up_state),
                )
            await status_msg.delete()
        except Exception as e:
            await safe_edit(status_msg, f"❌ **Error:** `{e}`")
        finally:
            ACTIVE_TASKS -= 1
            shutil.rmtree(wdir, ignore_errors=True)


# ===================== WEB SERVER (KEEP-ALIVE FOR RENDER) =====================

async def health_handler(request):
    return web.json_response({
        "status": "alive",
        "uptime": format_time(time.time() - BOT_START_TIME),
        "active_tasks": ACTIVE_TASKS,
    })


async def start_web_server():
    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/health", health_handler)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", Config.PORT)
    await site.start()
    print(f"🌐 Keep-Alive Web Server listening on port {Config.PORT}")


async def main():
    await start_web_server()
    await app.start()
    print("🤖 All-in-One Media Bot Started Successfully!")
    await idle()
    await app.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
