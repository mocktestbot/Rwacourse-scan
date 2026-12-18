import os
import re
import time
import string
import asyncio
import datetime
import psutil
from pyrogram import Client, filters
from pyrogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    Message,
    CallbackQuery,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
)
from pyrogram.errors import MessageNotModified, FloodWait

from config import API_ID, API_HASH, BOT_TOKEN, ADMIN_IDS, PUBLIC_URL, EXPORT_TMP_DIR
from db import (
    get_settings,
    update_setting,
    list_servers,
    get_server,
    get_scanned_course,
    list_scanned_courses,
    update_course_meta,
    get_uploaded_lesson_map,
    enqueue_termux_job,
    list_workers,
    get_error_logs,
    clear_error_logs,
    create_magic_token,
    get_full_dashboard_stats,
    import_legacy_mongo_data,
    global_search_vault,
    create_vip_key,
    log_error,
)
from scanner import (
    sync_server_batch_list,
    run_batch_turbo_scan,
    run_daily_auto_scan_all,
    retest_locked_courses,
    SCAN_STATE,
)
from exporters import (
    safe_filename,
    build_tree_and_flat_txt,
    build_m3u_playlist,
    build_offline_html,
    export_dual_vault_zip,
    format_rich_txt_caption,
    import_txt_into_vault,
)

bot = Client("rwa_render_brain_v5", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
BOT_UI = {}
_LIVE_PROG_MSG = {"chat_id": None, "msg_id": None, "last_ts": 0.0}


def get_ui(uid: int) -> dict:
    if uid not in BOT_UI:
        BOT_UI[uid] = {"server_slug": "rwa_main", "prompt": None, "multi_sel": set(), "quality": "best", "link_mode": "original"}
    return BOT_UI[uid]


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


async def safe_edit(msg, text: str, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except MessageNotModified:
        pass
    except FloodWait as e:
        await asyncio.sleep(e.value)
    except Exception:
        pass


async def notify_admins(text: str):
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, disable_web_page_preview=True)
        except Exception:
            pass


async def send_auto_txt_to_archive(server_slug: str, course_id: str):
    """Automatically delivers latest .txt with exact Total Timing caption to TXT Archive Channel."""
    st = await get_settings()
    ch = st.get("txt_archive_channel")
    if not ch:
        return
    doc = await get_scanned_course(server_slug, course_id)
    if not doc or not doc.get("tree"):
        return
    srv = await get_server(server_slug) or {}
    t_tree, _ = build_tree_and_flat_txt(doc["tree"], srv.get("name", server_slug), doc.get("batch_status", "live"), "original", srv.get("base_url", ""))
    fpath = os.path.join(EXPORT_TMP_DIR, f"{server_slug}_{safe_filename(doc['title'])}_{course_id}.txt")
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(t_tree)
    try:
        await bot.send_document(int(ch), fpath, caption=format_rich_txt_caption(doc, srv.get("name", server_slug)))
    finally:
        if os.path.exists(fpath):
            os.remove(fpath)


async def send_nightly_backup_zip():
    st = await get_settings()
    ch = st.get("backup_channel") or (ADMIN_IDS[0] if ADMIN_IDS else None)
    if not ch:
        return
    zp = await export_dual_vault_zip(None)
    try:
        await bot.send_document(int(ch), zp, caption=f"🌙 **Nightly Auto-Backup ZIP**\n🕒 `{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}`")
        await update_setting("last_nightly_backup", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    finally:
        if os.path.exists(zp):
            os.remove(zp)


async def update_telegram_live_progress(state: dict):
    """Updates single Telegram live progress card (max once every 4s) with Pause/Resume/Skip/Stop."""
    if not _LIVE_PROG_MSG["chat_id"] or not _LIVE_PROG_MSG["msg_id"]:
        return
    now = time.time()
    if (now - _LIVE_PROG_MSG["last_ts"]) < 4.0 and state.get("running"):
        return
    _LIVE_PROG_MSG["last_ts"] = now
    done = state.get("done_classes", 0)
    tot = max(state.get("total_classes", 0), done, 1)
    pct = min(100, int((done / tot) * 100))
    bar = "█" * (pct // 10) + "░" * (10 - pct // 10)
    txt = (
        f"🚀 **LIVE TURBO SCAN (`{state.get('speed_mode','turbo').upper()}`)**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📚 **Batch:** `{state.get('current_course','')[:40]}` ({state.get('done_courses',0)}/{state.get('total_courses',0)})\n"
        f"📊 `[{bar}] {pct}%` (`{done}/{tot}` classes)\n"
        f"⚡ **Speed:** `{state.get('scan_speed_cpm',0)} cls/min` | ⏱️ **ETA:** `{state.get('eta_str','--:--')}`\n"
        f"📡 `{state.get('detail','')}`"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("▶️ Resume" if state.get("paused") else "⏸️ Pause", callback_data="scan_ctrl:toggle_pause"),
        InlineKeyboardButton("⏭️ Skip", callback_data="scan_ctrl:skip"),
        InlineKeyboardButton("🛑 Stop", callback_data="scan_ctrl:stop"),
    ]])
    try:
        await bot.edit_message_text(_LIVE_PROG_MSG["chat_id"], _LIVE_PROG_MSG["msg_id"], txt, reply_markup=kb)
    except Exception:
        pass


def _badge(doc: dict) -> str:
    if doc.get("locked_source"):
        return "🔒"
    if not doc.get("is_scanned"):
        return "⬜"
    return "📼" if doc.get("batch_status") == "recorded" else "✅"


@bot.on_message(filters.command(["start", "menu"]) & filters.private)
async def start_cmd(client, message: Message):
    if not is_admin(message.from_user.id):
        return
    ui = get_ui(message.from_user.id)
    srv = await get_server(ui["server_slug"]) or {"name": ui["server_slug"], "slug": ui["server_slug"]}
    stats = await get_full_dashboard_stats(ui["server_slug"])

    rows = []
    if PUBLIC_URL.startswith("https://"):
        tok = await create_magic_token("admin", "superadmin", 86400 * 7)
        rows.append([InlineKeyboardButton("🖥️ Open 3D Aasmani Panel v5", web_app=WebAppInfo(url=f"{PUBLIC_URL}/?magic={tok}"))])

    rows.extend([
        [InlineKeyboardButton(f"🌐 {srv['name'][:18]}", callback_data="pick_server"),
         InlineKeyboardButton("🔄 Sync List", callback_data="sync_srv")],
        [InlineKeyboardButton("🔍 Search Course", callback_data="ask_search"),
         InlineKeyboardButton("🔤 A-Z Courses", callback_data="az_menu")],
        [InlineKeyboardButton("✅ Saved Courses", callback_data="list_scanned:0"),
         InlineKeyboardButton("🚀 Multi Turbo Scan", callback_data="multi_scan:0")],
        [InlineKeyboardButton("🆕 New Update (Delta)", callback_data="run_daily"),
         InlineKeyboardButton("🔓 Re-Test Locked", callback_data="retest_locked")],
        [InlineKeyboardButton("📊 Pro Stats", callback_data="pro_stats"),
         InlineKeyboardButton("📥 Import Old DB", callback_data="imp_legacy")],
        [InlineKeyboardButton("🚨 Error Logs", callback_data="err_logs:ALL"),
         InlineKeyboardButton("📱 Termux", callback_data="termux_st")],
    ])

    await message.reply_text(
        f"⚡ **RWA Hybrid Pro v5 Ultra Pro Max**\n\n"
        f"🌐 **Server:** `{srv['name']}` (`{srv['slug']}`)\n"
        f"📚 **Courses:** `{stats['scanned_courses']}/{stats['total_courses']}` Saved | "
        f"🔴 `{stats['live_courses']}` Live | 📼 `{stats['recorded_courses']}` Rec | 🔒 `{stats['locked_courses']}` Locked\n"
        f"⏱️ **Total Timing:** `{stats['total_timing']}` | 🎬 `{stats['part1_videos']}V` • 📑 `{stats['part1_pdfs']}P`\n"
        f"⚡ **Speeds:** Scan `{SCAN_STATE['scan_speed_cpm']} cls/m` | DL `{stats['dl_speed']}` | UL `{stats['up_speed']}`\n"
        f"🗄️ **MongoDB:** `{stats['storage']['primary_mb']} / 512 MB` (`{stats['storage']['primary_pct']}%`)",
        reply_markup=InlineKeyboardMarkup(rows),
    )


@bot.on_message(filters.command("panel") & filters.private)
async def panel_cmd(client, message: Message):
    if not is_admin(message.from_user.id):
        return
    tok = await create_magic_token("admin", "superadmin", 86400 * 7)
    base = PUBLIC_URL or "http://localhost:10000"
    url = f"{base}/?magic={tok}"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Open 3D Aasmani Panel", web_app=WebAppInfo(url=url))]]) if base.startswith("https://") else None
    await message.reply_text(f"🛡️ **1-Click Magic Admin Link (7 Days):**\n\n`{url}`", reply_markup=kb)


@bot.on_message(filters.command("vipkey") & filters.private)
async def vipkey_cmd(client, message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 30
    note = " ".join(parts[2:]) if len(parts) > 2 else "Telegram Generated"
    k = await create_vip_key(days, note, f"tg_{message.from_user.id}")
    await message.reply_text(
        f"🔑 **VIP Access Pass Generated!**\n\n"
        f"🎫 **Key:** `{k['code']}`\n"
        f"⏳ **Validity:** `{days} Days` (Expires `{k['expires_iso'][:10]}`)\n"
        f"📝 **Note:** `{note}`"
    )


@bot.on_message(filters.document & filters.private)
async def direct_txt_import_handler(client, message: Message):
    """Send any .txt file directly to Bot -> auto-imports into Vault & Mini Website!"""
    if not is_admin(message.from_user.id):
        return
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".txt"):
        return
    wait = await message.reply_text("📥 Importing `.txt` course into Vault & Mini Website...")
    fpath = await message.download(file_name=os.path.join(EXPORT_TMP_DIR, f"in_{int(time.time())}.txt"))
    try:
        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read()
        cname = (message.caption or os.path.splitext(doc.file_name)[0]).strip()
        res = await import_txt_into_vault(raw, cname, server_slug="custom_txt")
        st = res["stats"]
        await wait.edit_text(
            f"✅ **`.txt` Imported Successfully!**\n\n"
            f"🎓 **Batch:** `{res['title']}` (ID: `{res['course_id']}`)\n"
            f"📂 **Subjects:** `{st['subjects']}` | 🎬 **Videos:** `{st['videos']}` | 📑 **PDFs:** `{st['pdfs']}`\n"
            f"🌐 Ab yeh Course Mirror aur Mini Website par live dikhega!"
        )
    except Exception as e:
        await wait.edit_text(f"❌ Import failed: `{e}`")
    finally:
        if fpath and os.path.exists(fpath):
            os.remove(fpath)


@bot.on_inline_query()
async def inline_search_handler(client, iq: InlineQuery):
    """Telegram Inline Search: @YourBot <topic/chapter/course>"""
    q = (iq.query or "").strip()
    if len(q) < 2:
        return await iq.answer([], cache_time=5)
    hits = await global_search_vault(q, "ALL", limit=15, public_only=True)
    articles = []
    for idx, h in enumerate(hits):
        v_txt = f"🎬 **Video:** {h['video_url']}\n" if h.get("video_url") else ""
        p_txt = "\n".join(f"📄 **PDF {i}:** {p['url']}" for i, p in enumerate(h.get("pdfs") or [], 1))
        body = f"🎓 **{h['course_title']}**\n📚 {h['subject']} › {h['topic']}\n📝 **{h['title']}**\n\n{v_txt}{p_txt}"
        articles.append(InlineQueryResultArticle(
            id=f"res_{idx}_{h['lesson_id']}",
            title=h["title"][:64],
            description=f"{h['course_title'][:36]} • {h['subject'][:20]}",
            input_message_content=InputTextMessageContent(body, disable_web_page_preview=True),
        ))
    await iq.answer(articles, cache_time=10)


@bot.on_message(filters.text & filters.private & ~filters.command(["start", "menu", "panel", "vipkey"]))
async def text_handler(client, message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        return
    ui = get_ui(uid)
    if ui.get("prompt") == "search":
        ui["prompt"] = None
        slug = ui["server_slug"]
        courses = await list_scanned_courses(slug)
        q = message.text.strip().lower()
        matches = [c for c in courses if q in c.get("title", "").lower() or q == str(c.get("course_id"))][:15]
        if not matches:
            return await message.reply_text("❌ Koi course nahi mila.")
        btns = [[InlineKeyboardButton(f"{_badge(c)} [P{c.get('priority',3)}] {c['title'][:36]}", callback_data=f"vc:{c['course_id']}")] for c in matches]
        return await message.reply_text(f"**{len(matches)} Courses Mile (`{slug}`):**", reply_markup=InlineKeyboardMarkup(btns))


@bot.on_callback_query()
async def cb_router(client, cb: CallbackQuery):
    uid = cb.from_user.id
    if not is_admin(uid):
        return await cb.answer("Not authorized", show_alert=True)
    ui = get_ui(uid)
    data = cb.data
    slug = ui["server_slug"]

    try:
        if data.startswith("scan_ctrl:"):
            act = data.split(":")[1]
            if act == "toggle_pause":
                SCAN_STATE["paused"] = not SCAN_STATE["paused"]
                await cb.answer("⏸️ Paused" if SCAN_STATE["paused"] else "▶️ Resumed")
            elif act == "skip":
                SCAN_STATE["skip_current"] = True
                await cb.answer("⏭️ Skipping current course...")
            elif act == "stop":
                SCAN_STATE["stop_requested"] = True
                await cb.answer("🛑 Stopping scan...")
            await update_telegram_live_progress(SCAN_STATE)
            return

        if data == "imp_legacy":
            await cb.answer("Importing Old DBs safely...")
            res = await import_legacy_mongo_data(slug)
            return await cb.message.reply_text(f"✅ **Old DB Import Complete!**\n• Part 1: `{res['imported_part1']}` | Part 2: `{res['imported_part2']}`")

        if data == "retest_locked":
            await cb.answer("Re-testing locked courses...")
            res = await retest_locked_courses(slug)
            return await cb.message.reply_text(f"🔓 **Re-Test Locked (`{slug}`):** Tested `{res['tested']}` | Unlocked `{res['unlocked_count']}`")

        if data == "pick_server":
            servers = await list_servers()
            btns = [[InlineKeyboardButton(f"{'✅ ' if s['slug']==slug else '🌐 '}{s['name']}", callback_data=f"set_srv:{s['slug']}")] for s in servers]
            await safe_edit(cb.message, "🌐 **Select Active Server:**", InlineKeyboardMarkup(btns))
            return await cb.answer()

        if data.startswith("set_srv:"):
            ui["server_slug"] = data.split(":")[1]
            ui["multi_sel"].clear()
            await cb.answer(f"Switched to {ui['server_slug']}")
            return await start_cmd(client, cb.message)

        if data == "sync_srv":
            await cb.answer("Syncing...")
            r = await sync_server_batch_list(slug)
            return await cb.message.reply_text(f"✅ `{slug}` Synced: `{r['total']}` batches (`+{r['new']}` new)")

        if data == "ask_search":
            ui["prompt"] = "search"
            await cb.message.reply_text(f"🔍 Course naam ya ID bhejo (`{slug}`):")
            return await cb.answer()

        if data == "pro_stats":
            t0 = time.monotonic()
            st = await get_full_dashboard_stats(slug)
            ping = int((time.monotonic() - t0) * 1000)
            mem = psutil.virtual_memory()
            stor = st["storage"]
            mbar = "█" * int(min(10, stor["primary_pct"] // 10)) + "░" * (10 - int(min(10, stor["primary_pct"] // 10)))
            text = (
                f"📊 **v5 ULTRA PRO MAX STATS (`{slug}`)**\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ **Ping:** `{ping}ms` | **Speed Mode:** `{st['speed_mode'].upper()}` | RAM `{mem.percent}%`\n"
                f"🏎️ **Speeds:** Scan `{SCAN_STATE['scan_speed_cpm']} cls/m` | DL `{st['dl_speed']}` | UL `{st['up_speed']}`\n"
                f"📚 **Courses:** `{st['scanned_courses']}/{st['total_courses']}` Saved | 🔒 `{st['locked_courses']}` Locked\n"
                f"🎬 **Videos:** `{st['part1_videos']}` | 📑 **PDFs:** `{st['part1_pdfs']}` | ⏱️ `{st['total_timing']}`\n"
                f"📱 **Termux:** `{st['workers_online']}/{st['workers_total']}` Online | Failed Queue: `{st['failed_uploads']}`\n"
                f"🗄️ **MongoDB:** `[{mbar}] {stor['primary_mb']}/512 MB ({stor['primary_pct']}%)`"
            )
            await safe_edit(cb.message, text, InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="pro_stats"), InlineKeyboardButton("💾 Backup ZIP", callback_data="dl_zip")]]))
            return await cb.answer()

        if data == "dl_zip":
            await cb.answer("Creating Full Backup ZIP...")
            zp = await export_dual_vault_zip(slug)
            try:
                await cb.message.reply_document(zp, caption=f"🗄️ **Full Vault Backup (`{slug}`)**")
            finally:
                if os.path.exists(zp):
                    os.remove(zp)
            return

        if data.startswith("err_logs:"):
            src = data.split(":")[1]
            logs = await get_error_logs(src, 12)
            body = "✅ Zero errors!" if not logs else f"🚨 **Error Logs (`{src}`):**\n```text\n" + "\n".join(f"[{l['created_at'][:19]}] [{l['source']}] {l['message']}" for l in logs)[:3400] + "\n```"
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(x, callback_data=f"err_logs:{x}") for x in ("ALL", "API", "PROXY", "TERMUX")],
                [InlineKeyboardButton("🔄 Refresh", callback_data=f"err_logs:{src}"), InlineKeyboardButton("🗑️ Clear", callback_data="clr_err")],
            ])
            await safe_edit(cb.message, body, kb)
            return await cb.answer()

        if data == "clr_err":
            await clear_error_logs()
            return await cb.answer("🗑️ Logs cleared!", show_alert=True)

        if data == "termux_st":
            ws = await list_workers()
            txt = "📱 No Termux worker online." if not ws else "\n".join(
                f"• **{w['id']}** {'🟢' if w.get('online') else '🔴'} | 🔋 `{w.get('battery_pct','?')}%` | 💾 `{w.get('free_gb','?')}GB`\n  `{w.get('current_status','Idle')}`"
                for w in ws
            )
            await safe_edit(cb.message, f"📱 **Termux Workers:**\n\n{txt}", InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="termux_st")]]))
            return await cb.answer()

        if data == "run_daily":
            if SCAN_STATE["running"]:
                return await cb.answer("⚠️ Scan already running!", show_alert=True)
            prog = await cb.message.reply_text("🚀 Starting Smart Delta Daily Scan...")
            _LIVE_PROG_MSG.update({"chat_id": prog.chat.id, "msg_id": prog.id, "last_ts": 0.0})
            asyncio.create_task(run_daily_auto_scan_all(notify_admins))
            return await cb.answer("⏰ Daily Smart Delta started!")

        if data == "az_menu":
            letters = list(string.ascii_uppercase) + ["0-9", "ALL"]
            rows = [[InlineKeyboardButton(ch, callback_data=f"az:{ch}:0") for ch in letters[i:i+6]] for i in range(0, len(letters), 6)]
            await safe_edit(cb.message, f"🔤 **A-Z Courses (`{slug}`):**", InlineKeyboardMarkup(rows))
            return await cb.answer()

        if data.startswith("az:"):
            _, letter, ps = data.split(":")
            page = int(ps)
            courses = await list_scanned_courses(slug)
            flt = [c for c in courses if letter == "ALL" or (re.sub(r"^[^A-Za-z0-9]+", "", c.get("title","")).upper().startswith(letter) if letter != "0-9" else bool(re.match(r"^\d", c.get("title",""))))]
            flt.sort(key=lambda x: x.get("title", "").lower())
            pages = max(1, (len(flt) + 9) // 10)
            page = max(0, min(page, pages - 1))
            btns = [[InlineKeyboardButton(f"{_badge(c)} {c['title'][:38]} ({c['course_id']})", callback_data=f"vc:{c['course_id']}")] for c in flt[page*10:(page+1)*10]]
            nav = ([InlineKeyboardButton("⬅️", callback_data=f"az:{letter}:{page-1}")] if page > 0 else []) + [InlineKeyboardButton("🔤", callback_data="az_menu")] + ([InlineKeyboardButton("➡️", callback_data=f"az:{letter}:{page+1}")] if page+1 < pages else [])
            btns.append(nav)
            await safe_edit(cb.message, f"🔤 **[{letter}] Page {page+1}/{pages}** (`{len(flt)}` total):", InlineKeyboardMarkup(btns))
            return await cb.answer()

        if data.startswith("list_scanned:"):
            page = int(data.split(":")[1])
            courses = await list_scanned_courses(slug, only_scanned=True)
            pages = max(1, (len(courses) + 9) // 10)
            page = max(0, min(page, pages - 1))
            btns = [[InlineKeyboardButton(f"{_badge(c)} {c['title'][:36]} ({(c.get('stats') or {}).get('videos',0)}V)", callback_data=f"vc:{c['course_id']}")] for c in courses[page*10:(page+1)*10]]
            nav = ([InlineKeyboardButton("⬅️", callback_data=f"list_scanned:{page-1}")] if page > 0 else []) + ([InlineKeyboardButton("➡️", callback_data=f"list_scanned:{page+1}")] if page+1 < pages else [])
            if nav:
                btns.append(nav)
            await safe_edit(cb.message, f"✅ **Saved Courses (`{slug}`)** — `{len(courses)}` total:", InlineKeyboardMarkup(btns))
            return await cb.answer()

        if data.startswith("multi_scan:"):
            page = int(data.split(":")[1])
            courses = await list_scanned_courses(slug)
            pages = max(1, (len(courses) + 9) // 10)
            page = max(0, min(page, pages - 1))
            btns = [[InlineKeyboardButton(f"{'☑️' if str(c['course_id']) in ui['multi_sel'] else '⬜'} {_badge(c)} {c['title'][:32]}", callback_data=f"mst:{c['course_id']}:{page}")] for c in courses[page*10:(page+1)*10]]
            nav = ([InlineKeyboardButton("⬅️", callback_data=f"multi_scan:{page-1}")] if page > 0 else []) + [InlineKeyboardButton(f"🚀 Turbo ({len(ui['multi_sel'])})", callback_data="ms_go")] + ([InlineKeyboardButton("➡️", callback_data=f"multi_scan:{page+1}")] if page+1 < pages else [])
            btns.append(nav)
            btns.append([InlineKeyboardButton("🆕 Delta Only", callback_data="ms_delta"), InlineKeyboardButton("Sel 10", callback_data=f"msp:{page}"), InlineKeyboardButton("Clear", callback_data=f"msc:{page}")])
            await safe_edit(cb.message, f"☑️ **Multi-Select Turbo Scan (`{slug}`)** — Selected: `{len(ui['multi_sel'])}`:", InlineKeyboardMarkup(btns))
            return await cb.answer()

        if data.startswith("mst:"):
            _, cid, p = data.split(":")
            ui["multi_sel"].discard(cid) if cid in ui["multi_sel"] else ui["multi_sel"].add(cid)
            cb.data = f"multi_scan:{p}"
            return await cb_router(client, cb)

        if data.startswith("msp:"):
            p = int(data.split(":")[1])
            for c in (await list_scanned_courses(slug))[p*10:(p+1)*10]:
                ui["multi_sel"].add(str(c["course_id"]))
            cb.data = f"multi_scan:{p}"
            return await cb_router(client, cb)

        if data.startswith("msc:"):
            ui["multi_sel"].clear()
            cb.data = f"multi_scan:{data.split(':')[1]}"
            return await cb_router(client, cb)

        if data in ("ms_go", "ms_delta"):
            if not ui["multi_sel"]:
                return await cb.answer("❌ Select at least 1 course!", show_alert=True)
            picked = list(ui["multi_sel"])
            ui["multi_sel"].clear()
            prog = await cb.message.reply_text(f"🚀 Starting Turbo Scan ({len(picked)} courses)...")
            _LIVE_PROG_MSG.update({"chat_id": prog.chat.id, "msg_id": prog.id, "last_ts": 0.0})
            asyncio.create_task(run_batch_turbo_scan(slug, picked, delta_only=(data == "ms_delta"), mode="delta" if data == "ms_delta" else "turbo", bot_notify_cb=notify_admins))
            return await cb.answer("🚀 Started!")

        if data.startswith("vc:"):
            cid = data.split(":")[1]
            doc = await get_scanned_course(slug, cid)
            if not doc:
                return await cb.answer("Not found", show_alert=True)
            up_map = await get_uploaded_lesson_map(slug, cid)
            st = doc.get("stats") or {}
            sm = doc.get("scan_mode", "off")
            lm = ui.get("link_mode", "original")
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📄 Tree TXT", callback_data=f"dl:{cid}:tree"), InlineKeyboardButton("📃 Flat TXT", callback_data=f"dl:{cid}:flat")],
                [InlineKeyboardButton(f"🔗 Links: {lm.upper()}", callback_data=f"tlm:{cid}"), InlineKeyboardButton("🌐 HTML", callback_data=f"dl:{cid}:html")],
                [InlineKeyboardButton("🆕 New Update", callback_data=f"du1:{cid}"), InlineKeyboardButton("🚀 Full Turbo", callback_data=f"fs1:{cid}")],
                [InlineKeyboardButton(f"🔄 {sm.upper()}", callback_data=f"csm:{cid}"), InlineKeyboardButton(f"📡 {doc.get('batch_status','live').upper()}", callback_data=f"cst:{cid}")],
                [InlineKeyboardButton(f"🎥 Q: {ui['quality'].upper()}", callback_data=f"cq:{cid}"), InlineKeyboardButton("📱 Queue Termux", callback_data=f"qt:{cid}")],
            ])
            await safe_edit(cb.message, format_rich_txt_caption(doc) + f"\n📦 **Uploaded (Part 2):** `{len(up_map)}/{st.get('classes',0)}`", kb)
            return await cb.answer()

        if data.startswith("tlm:"):
            cid = data.split(":")[1]
            ui["link_mode"] = "playable" if ui.get("link_mode") == "original" else "original"
            cb.data = f"vc:{cid}"
            return await cb_router(client, cb)

        if data.startswith("csm:"):
            cid = data.split(":")[1]
            doc = await get_scanned_course(slug, cid)
            order = ["off", "daily", "one_time"]
            await update_course_meta(slug, cid, {"scan_mode": order[(order.index(doc.get("scan_mode", "off")) + 1) % 3]})
            cb.data = f"vc:{cid}"
            return await cb_router(client, cb)

        if data.startswith("cst:"):
            cid = data.split(":")[1]
            doc = await get_scanned_course(slug, cid)
            await update_course_meta(slug, cid, {"batch_status": "recorded" if doc.get("batch_status","live") == "live" else "live"})
            cb.data = f"vc:{cid}"
            return await cb_router(client, cb)

        if data.startswith("cq:"):
            cid = data.split(":")[1]
            order = ["best", "1080", "720", "480", "360"]
            ui["quality"] = order[(order.index(ui.get("quality", "best")) + 1) % 5]
            cb.data = f"vc:{cid}"
            return await cb_router(client, cb)

        if data.startswith(("fs1:", "du1:")):
            cid = data.split(":")[1]
            is_delta = data.startswith("du1:")
            prog = await cb.message.reply_text(f"🚀 Starting {'New Update (Delta)' if is_delta else 'Full Turbo Scan'}...")
            _LIVE_PROG_MSG.update({"chat_id": prog.chat.id, "msg_id": prog.id, "last_ts": 0.0})
            asyncio.create_task(run_batch_turbo_scan(slug, [cid], delta_only=is_delta, force_refresh_links=(not is_delta), mode="delta" if is_delta else "turbo", bot_notify_cb=notify_admins))
            return await cb.answer("🚀 Started!")

        if data.startswith("qt:"):
            cid = data.split(":")[1]
            doc = await get_scanned_course(slug, cid)
            if not doc or not doc.get("is_scanned"):
                return await cb.answer("❌ Pehle scan karo!", show_alert=True)
            jid = await enqueue_termux_job(slug, cid, doc["title"], "upload_course", ui.get("quality", "best"))
            return await cb.answer(f"📱 Termux Queue #{jid} added!", show_alert=True)

        if data.startswith("dl:"):
            _, cid, fmt = data.split(":")
            doc = await get_scanned_course(slug, cid)
            if not doc or not doc.get("tree"):
                return await cb.answer("❌ Course abhi scan nahi hua!", show_alert=True)
            srv = await get_server(slug) or {}
            lm = ui.get("link_mode", "original")
            ext = "txt" if fmt in ("tree", "flat") else fmt
            fpath = os.path.join(EXPORT_TMP_DIR, f"{slug}_{safe_filename(doc['title'])}_{cid}.{ext}")
            if fmt in ("tree", "flat"):
                t_tr, t_fl = build_tree_and_flat_txt(doc["tree"], srv.get("name", slug), doc.get("batch_status", "live"), lm, srv.get("base_url", ""))
                content = t_fl if fmt == "flat" else t_tr
            elif fmt == "m3u":
                content = build_m3u_playlist(doc["tree"], lm, srv.get("base_url", ""))
            else:
                content = build_offline_html(doc["tree"], srv.get("name", slug))
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(content)
            await cb.message.reply_document(fpath, caption=format_rich_txt_caption(doc, srv.get("name", slug)))
            if os.path.exists(fpath):
                os.remove(fpath)
            return await cb.answer()

    except Exception as e:
        await log_error("BOT", f"Callback err ({data}): {e}", "", slug)
        await cb.answer(f"Error: {str(e)[:70]}", show_alert=True)
