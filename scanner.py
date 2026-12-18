import time
import secrets
import asyncio
import datetime
from collections import deque

from config import SPEED_PROFILES, DEFAULT_LOCKED_ERROR_STREAK
from db import (
    get_settings,
    update_setting,
    list_servers,
    get_server,
    get_scanned_course,
    list_scanned_courses,
    register_batch_stub,
    flush_course_tree,
    update_course_meta,
    record_course_diff_and_status,
    enqueue_termux_job,
    save_checkpoint,
    clear_checkpoint,
    get_active_checkpoints,
    recover_stuck_jobs,
    deduplicate_tree,
    log_error,
)
from server_engine import (
    fetch_server_batches,
    fetch_server_paginated,
    fetch_server_play,
    audit_course_links,
)

LIVE_CONSOLE = deque(maxlen=160)

SCAN_STATE = {
    "running": False,
    "paused": False,
    "skip_current": False,
    "stop_requested": False,
    "mode": "idle",
    "speed_mode": "turbo",
    "server_slug": "",
    "current_course": "",
    "current_course_id": "",
    "done_courses": 0,
    "total_courses": 0,
    "done_classes": 0,
    "total_classes": 0,
    "eta_str": "--:--",
    "subjects_live": [],
    "scan_speed_cpm": 0.0,
    "saved_items_live": 0,
    "time_limit_min": 0,
    "started_ts": 0.0,
    "detail": "Idle",
}

BOT_AUTO_TXT_CB = None
BOT_PROGRESS_CB = None
BOT_BACKUP_CB = None


def console_log(msg: str):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    LIVE_CONSOLE.append(f"[{ts}] {msg}")


def _fmt_eta(sec: float) -> str:
    if not sec or sec <= 0 or sec > 86400:
        return "--:--"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


async def _wait_if_paused(stop_check):
    while SCAN_STATE["paused"] and not stop_check():
        SCAN_STATE["detail"] = "⏸️ Paused by admin — tap Resume to continue"
        await asyncio.sleep(1.0)


async def sync_server_batch_list(server_slug: str) -> dict:
    batches = await fetch_server_batches(server_slug)
    new_cnt = 0
    for b in batches:
        if b.get("id") and await register_batch_stub(server_slug, b["id"], b["title"], b.get("thumbnail", "")):
            new_cnt += 1
    console_log(f"Synced {len(batches)} batches from '{server_slug}' (+{new_cnt} new)")
    return {"total": len(batches), "new": new_cnt}


def _build_existing_maps(doc: dict) -> tuple:
    sub_map, chap_map, les_map = {}, {}, {}
    if doc and doc.get("tree"):
        for s in (doc["tree"].get("subjects") or []):
            sid = str(s.get("id", ""))
            sub_map[sid] = s
            for c in (s.get("chapters") or []):
                chid = str(c.get("id", ""))
                chap_map[f"{sid}::{chid}"] = c
                for l in (c.get("lessons") or []):
                    les_map[str(l.get("id", ""))] = l
    return sub_map, chap_map, les_map


async def scan_single_course_turbo(
    server_slug: str,
    course_id: str,
    delta_only: bool = False,
    force_refresh_links: bool = False,
    deadline_ts: float = 0.0,
) -> dict:
    """
    v5 TURBO PARALLEL SCANNER (1-2 min/course):
    - 10 Parallel Async Workers (Turbo) / 5 (Fast) / 2 (Safe)
    - Smart lessonCount mismatch skip in delta_only mode (90% fewer API calls)
    - Skips empty lessons (hasVideo=False & pdfCount=0)
    - 10-11 consecutive errors with 0 valid links -> auto-marks course Locked & skips immediately
    - Batched MongoDB flush (every 15 classes / topic) with zero duplicates
    """
    server = await get_server(server_slug)
    if not server:
        raise ValueError(f"Server '{server_slug}' not found")

    st = await get_settings()
    smode = st.get("speed_mode", "turbo")
    profile = SPEED_PROFILES.get(smode, SPEED_PROFILES["turbo"])
    concurrency = profile["concurrency"]
    locked_threshold = int(st.get("locked_error_streak", DEFAULT_LOCKED_ERROR_STREAK))

    doc = await get_scanned_course(server_slug, course_id)
    title = (doc or {}).get("title") or f"Batch {course_id}"
    thumb = (doc or {}).get("thumbnail") or ""
    skips = (doc or {}).get("skips") or {}

    if skips.get("course"):
        console_log(f"Skipping course {title} (marked skipped)")
        return {"skipped": True, "locked": False, "timed_out": False, "new_items": [], "updated_items": []}

    tree = deduplicate_tree((doc or {}).get("tree") or {
        "server_slug": server_slug, "course_id": str(course_id),
        "title": title, "thumbnail": thumb, "subjects": [],
    })
    sub_map, chap_map, les_map = _build_existing_maps(doc)

    stop_check = lambda: (
        SCAN_STATE["stop_requested"]
        or SCAN_STATE["skip_current"]
        or (deadline_ts > 0 and time.time() >= deadline_ts)
    )

    async def status_cb(msg):
        SCAN_STATE["detail"] = msg
        console_log(msg)

    SCAN_STATE["speed_mode"] = smode
    SCAN_STATE["current_course_id"] = str(course_id)
    SCAN_STATE["done_classes"] = 0
    SCAN_STATE["total_classes"] = 0
    SCAN_STATE["eta_str"] = "--:--"

    subjects = await fetch_server_paginated(server, "subjects", course_id, status_cb=status_cb, stop_check=stop_check)
    if not subjects:
        console_log(f"⚠️ No subjects returned for {title} ({course_id})")
        return {"skipped": False, "locked": False, "timed_out": False, "new_items": [], "updated_items": []}

    skip_subs = set(str(x) for x in skips.get("subjects", []))
    skip_chaps = set(str(x) for x in skips.get("chapters", []))
    skip_les = set(str(x) for x in skips.get("lessons", []))

    SCAN_STATE["subjects_live"] = [
        {"id": str(s["id"]), "title": s.get("title", ""), "status": "queued", "classes": 0}
        for s in subjects if str(s["id"]) not in skip_subs
    ]

    # Estimate total classes from subject lessonCount for live ETA bar
    est_total = sum(int(s.get("lessonCount") or 0) for s in subjects if str(s["id"]) not in skip_subs)
    SCAN_STATE["total_classes"] = est_total

    new_items, updated_items = [], []
    consec_errors = 0
    valid_fetched = 0
    course_locked = False
    timed_out = False
    session_start = time.monotonic()
    scanned_session = 0
    sem = asyncio.Semaphore(concurrency)

    live_idx = 0
    for sub in subjects:
        sid = str(sub["id"])
        if sid in skip_subs:
            continue
        await _wait_if_paused(stop_check)
        if stop_check():
            timed_out = (deadline_ts > 0 and time.time() >= deadline_ts)
            break

        # Find or create Subject node in tree
        sub_node = next((x for x in tree["subjects"] if str(x.get("id")) == sid), None)
        if not sub_node:
            sub_node = {"id": sid, "title": sub.get("title", ""), "thumbnail": sub.get("thumbnailUrl") or "", "lessonCount": sub.get("lessonCount", 0), "chapters": []}
            tree["subjects"].append(sub_node)
        else:
            if sub.get("title"):
                sub_node["title"] = sub["title"]
            if sub.get("thumbnailUrl"):
                sub_node["thumbnail"] = sub["thumbnailUrl"]

        # Smart lessonCount skip for Delta New Update Mode (90% faster!)
        existing_sub_lessons = sum(len(c.get("lessons") or []) for c in sub_node.get("chapters") or [])
        remote_sub_cnt = int(sub.get("lessonCount") or 0)
        if delta_only and not force_refresh_links and remote_sub_cnt > 0 and existing_sub_lessons >= remote_sub_cnt:
            if live_idx < len(SCAN_STATE["subjects_live"]):
                SCAN_STATE["subjects_live"][live_idx]["status"] = "saved"
                SCAN_STATE["subjects_live"][live_idx]["classes"] = existing_sub_lessons
            SCAN_STATE["done_classes"] += existing_sub_lessons
            live_idx += 1
            continue

        if live_idx < len(SCAN_STATE["subjects_live"]):
            SCAN_STATE["subjects_live"][live_idx]["status"] = "scanning"

        SCAN_STATE["detail"] = f"⚡ {sub.get('title','')[:30]} (Fetching topics...)"
        chapters = await fetch_server_paginated(server, "chapters", course_id, subject_id=sid, status_cb=status_cb, stop_check=stop_check)
        sub_classes_cnt = 0

        for chap in chapters:
            await _wait_if_paused(stop_check)
            if stop_check() or course_locked:
                timed_out = (deadline_ts > 0 and time.time() >= deadline_ts)
                break
            chid = str(chap["id"])
            if chid in skip_chaps:
                continue

            chap_node = next((x for x in sub_node["chapters"] if str(x.get("id")) == chid), None)
            if not chap_node:
                chap_node = {"id": chid, "title": chap.get("title", ""), "lessonCount": chap.get("lessonCount", 0), "lessons": []}
                sub_node["chapters"].append(chap_node)
            elif chap.get("title"):
                chap_node["title"] = chap["title"]

            existing_chap_cnt = len(chap_node.get("lessons") or [])
            remote_chap_cnt = int(chap.get("lessonCount") or 0)
            if delta_only and not force_refresh_links and remote_chap_cnt > 0 and existing_chap_cnt >= remote_chap_cnt:
                sub_classes_cnt += existing_chap_cnt
                SCAN_STATE["done_classes"] += existing_chap_cnt
                continue

            lessons = await fetch_server_paginated(server, "lessons", course_id, subject_id=sid, chapter_id=chid, status_cb=status_cb, stop_check=stop_check)
            if not lessons:
                continue

            # Split lessons: cached/empty vs ones needing parallel play.php fetch
            to_fetch = []
            for les in lessons:
                lid = str(les["id"])
                if lid in skip_les:
                    continue
                raw_les = les.get("raw") or {}
                has_vid = raw_les.get("hasVideo", True)
                pdf_cnt = int(raw_les.get("pdfCount", 0) or 0)
                dur_sec = int(raw_les.get("durationSeconds", 0) or 0)
                prev_l = les_map.get(lid)
                already_has = bool(prev_l and (prev_l.get("video_url") or prev_l.get("pdfs")))

                if already_has and not force_refresh_links:
                    # Keep existing media, just update title/duration if missing
                    if dur_sec > 0 and not prev_l.get("duration"):
                        prev_l["duration"] = dur_sec
                    sub_classes_cnt += 1
                    SCAN_STATE["done_classes"] += 1
                    continue

                if not has_vid and pdf_cnt == 0:
                    # Upcoming/empty class — don't waste play.php call
                    node_l = {
                        "id": lid, "title": les.get("title", ""), "thumbnail": les.get("thumbnailUrl") or "",
                        "video_url": "", "pdfs": [], "duration": dur_sec,
                    }
                    if lid not in les_map:
                        chap_node["lessons"].append(node_l)
                        les_map[lid] = node_l
                    sub_classes_cnt += 1
                    SCAN_STATE["done_classes"] += 1
                    continue

                to_fetch.append((les, dur_sec))

            # Parallel Turbo Batch Processing (10 workers at once!)
            if to_fetch:
                batch_size = max(concurrency, profile["flush_every"])
                for b_start in range(0, len(to_fetch), batch_size):
                    await _wait_if_paused(stop_check)
                    if stop_check() or course_locked:
                        timed_out = (deadline_ts > 0 and time.time() >= deadline_ts)
                        break

                    chunk = to_fetch[b_start:b_start + batch_size]

                    async def _fetch_one(les_item, dur_sec):
                        async with sem:
                            if stop_check() or course_locked:
                                return les_item, dur_sec, None
                            play = await fetch_server_play(server, course_id, str(les_item["id"]), status_cb=status_cb, stop_check=stop_check)
                            return les_item, dur_sec, play

                    results = await asyncio.gather(*(_fetch_one(l, d) for l, d in chunk))

                    for les_item, dur_sec, play in results:
                        if play is None:
                            continue
                        lid = str(les_item["id"])
                        is_err = bool(play.get("_not_entitled") or play.get("_http_error"))
                        has_media = bool(play.get("video_url") or play.get("pdfs"))

                        if is_err or not has_media:
                            consec_errors += 1
                            if valid_fetched == 0 and consec_errors >= locked_threshold:
                                course_locked = True
                                break
                            continue

                        consec_errors = 0
                        valid_fetched += 1
                        payload = {
                            "id": lid,
                            "title": les_item.get("title", ""),
                            "thumbnail": play.get("thumbnail") or les_item.get("thumbnailUrl") or "",
                            "video_url": play.get("video_url", ""),
                            "pdfs": play.get("pdfs") or [],
                            "duration": dur_sec,
                        }
                        prev_l = les_map.get(lid)
                        if not prev_l:
                            chap_node["lessons"].append(payload)
                            les_map[lid] = payload
                            new_items.append((sub, chap, payload))
                        else:
                            changed = (prev_l.get("video_url") != payload["video_url"]) or (len(prev_l.get("pdfs") or []) != len(payload["pdfs"]))
                            prev_l.update(payload)
                            if changed:
                                updated_items.append((sub, chap, payload))

                        sub_classes_cnt += 1
                        scanned_session += 1
                        SCAN_STATE["done_classes"] += 1
                        SCAN_STATE["saved_items_live"] += 1

                    elapsed = max(time.monotonic() - session_start, 0.2)
                    cpm = round((scanned_session / elapsed) * 60.0, 1)
                    SCAN_STATE["scan_speed_cpm"] = cpm
                    rem = max(0, SCAN_STATE["total_classes"] - SCAN_STATE["done_classes"])
                    SCAN_STATE["eta_str"] = _fmt_eta((rem / max(cpm, 1.0)) * 60.0) if rem > 0 and cpm > 0 else "--:--"
                    SCAN_STATE["detail"] = f"🚀 {sub.get('title','')[:20]} › {chap.get('title','')[:22]} ({SCAN_STATE['done_classes']}/{SCAN_STATE['total_classes'] or '?'})"

                    # Batched MongoDB Flush (Instant save without slowing down!)
                    if not course_locked and (new_items or updated_items):
                        await flush_course_tree(server_slug, course_id, tree, title=title, thumbnail=thumb)

                    if BOT_PROGRESS_CB:
                        asyncio.create_task(BOT_PROGRESS_CB(SCAN_STATE))

            if course_locked:
                break

        if course_locked:
            await update_course_meta(server_slug, course_id, {"locked_source": True, "scan_mode": "off"})
            console_log(f"🔒 Course {course_id} ({title[:28]}) hit {consec_errors} consecutive errors -> Auto-Marked LOCKED & Skipped!")
            return {"skipped": True, "locked": True, "timed_out": False, "new_items": [], "updated_items": []}

        # Flush after every subject completes
        await flush_course_tree(server_slug, course_id, tree, title=title, thumbnail=thumb)
        if live_idx < len(SCAN_STATE["subjects_live"]):
            SCAN_STATE["subjects_live"][live_idx]["status"] = "saved"
            SCAN_STATE["subjects_live"][live_idx]["classes"] = sub_classes_cnt
        console_log(f"✅ Subject Saved: {sub.get('title','')[:30]} ({sub_classes_cnt} classes | {SCAN_STATE['scan_speed_cpm']} cls/m)")
        live_idx += 1

    await record_course_diff_and_status(server_slug, course_id, title, new_items, updated_items)

    # Auto-TXT Delivery to Archive Channel if new/updated content arrived
    if BOT_AUTO_TXT_CB and (new_items or updated_items or not (doc or {}).get("is_scanned")):
        try:
            await BOT_AUTO_TXT_CB(server_slug, course_id)
        except Exception as e:
            await log_error("BOT", f"Auto-TXT send err: {e}", "", server_slug, course_id)

    # VIP Watchlist Auto-Enqueue to Termux
    fresh_meta = await get_scanned_course(server_slug, course_id) or {}
    if fresh_meta.get("watchlist") and (new_items or updated_items):
        changed = new_items + updated_items
        tasks = [({"id": s["id"], "title": s["title"], "thumbnailUrl": s.get("thumbnailUrl", "")}, {"id": c["id"], "title": c["title"]}, l) for s, c, l in changed]
        q = (fresh_meta.get("custom_rules") or {}).get("quality") or server.get("default_quality") or st.get("quality", "best")
        await enqueue_termux_job(server_slug, course_id, title, job_type="upload_tasks", quality=q, tasks=tasks)

    return {"skipped": False, "locked": False, "timed_out": timed_out, "new_items": new_items, "updated_items": updated_items}


# ================= GRANULAR RECHECK, AUTO-HEALER & RETEST LOCKED =================
async def recheck_single_subject(server_slug: str, course_id: str, subject_id: str, force_refresh: bool = True) -> dict:
    server = await get_server(server_slug)
    doc = await get_scanned_course(server_slug, course_id)
    if not server or not doc:
        raise ValueError("Server or course not found")
    tree = deduplicate_tree(doc.get("tree") or {"server_slug": server_slug, "course_id": str(course_id), "title": doc.get("title", ""), "subjects": []})
    sid = str(subject_id)
    sub_node = next((s for s in tree["subjects"] if str(s["id"]) == sid), None)
    if not sub_node:
        sub_node = {"id": sid, "title": f"Subject {sid}", "thumbnail": "", "chapters": []}
        tree["subjects"].append(sub_node)
    _, _, les_map = _build_existing_maps(doc)
    sem = asyncio.Semaphore(8)
    added = updated = 0

    for chap in await fetch_server_paginated(server, "chapters", course_id, subject_id=sid):
        chid = str(chap["id"])
        chap_node = next((c for c in sub_node["chapters"] if str(c["id"]) == chid), None)
        if not chap_node:
            chap_node = {"id": chid, "title": chap.get("title", ""), "lessons": []}
            sub_node["chapters"].append(chap_node)
        lessons = await fetch_server_paginated(server, "lessons", course_id, subject_id=sid, chapter_id=chid)

        async def _go(les):
            lid = str(les["id"])
            prev = les_map.get(lid)
            if not force_refresh and prev and (prev.get("video_url") or prev.get("pdfs")):
                return None
            async with sem:
                play = await fetch_server_play(server, course_id, lid)
            return les, play

        for res in await asyncio.gather(*(_go(l) for l in lessons)):
            if not res:
                continue
            les, play = res
            if not play or play.get("_not_entitled") or play.get("_http_error"):
                continue
            lid = str(les["id"])
            dur = int(((les.get("raw") or {}).get("durationSeconds")) or 0)
            payload = {"id": lid, "title": les.get("title", ""), "thumbnail": play.get("thumbnail") or les.get("thumbnailUrl") or "", "video_url": play.get("video_url", ""), "pdfs": play.get("pdfs") or [], "duration": dur}
            if lid not in les_map:
                chap_node["lessons"].append(payload)
                les_map[lid] = payload
                added += 1
            else:
                les_map[lid].update(payload)
                updated += 1

    await flush_course_tree(server_slug, course_id, tree)
    return {"added": added, "updated": updated}


async def recheck_single_chapter(server_slug: str, course_id: str, subject_id: str, chapter_id: str, force_refresh: bool = True) -> dict:
    server = await get_server(server_slug)
    doc = await get_scanned_course(server_slug, course_id)
    if not server or not doc:
        raise ValueError("Server or course not found")
    tree = deduplicate_tree(doc.get("tree") or {"server_slug": server_slug, "course_id": str(course_id), "title": doc.get("title", ""), "subjects": []})
    sid, chid = str(subject_id), str(chapter_id)
    sub_node = next((s for s in tree["subjects"] if str(s["id"]) == sid), None)
    chap_node = next((c for c in (sub_node or {}).get("chapters", []) if str(c["id"]) == chid), None)
    if not chap_node:
        raise ValueError("Topic not found")
    _, _, les_map = _build_existing_maps(doc)
    sem = asyncio.Semaphore(8)
    added = updated = 0

    lessons = await fetch_server_paginated(server, "lessons", course_id, subject_id=sid, chapter_id=chid)

    async def _go(les):
        lid = str(les["id"])
        prev = les_map.get(lid)
        if not force_refresh and prev and (prev.get("video_url") or prev.get("pdfs")):
            return None
        async with sem:
            return les, await fetch_server_play(server, course_id, lid)

    for res in await asyncio.gather(*(_go(l) for l in lessons)):
        if not res:
            continue
        les, play = res
        if not play or play.get("_not_entitled") or play.get("_http_error"):
            continue
        lid = str(les["id"])
        dur = int(((les.get("raw") or {}).get("durationSeconds")) or 0)
        payload = {"id": lid, "title": les.get("title", ""), "thumbnail": play.get("thumbnail") or les.get("thumbnailUrl") or "", "video_url": play.get("video_url", ""), "pdfs": play.get("pdfs") or [], "duration": dur}
        if lid not in les_map:
            chap_node["lessons"].append(payload)
            les_map[lid] = payload
            added += 1
        else:
            les_map[lid].update(payload)
            updated += 1

    await flush_course_tree(server_slug, course_id, tree)
    return {"added": added, "updated": updated}


async def recheck_single_lesson(server_slug: str, course_id: str, subject_id: str, chapter_id: str, lesson_id: str) -> dict:
    server = await get_server(server_slug)
    doc = await get_scanned_course(server_slug, course_id)
    if not server or not doc:
        raise ValueError("Server or course not found")
    play = await fetch_server_play(server, course_id, str(lesson_id))
    if not play or play.get("_not_entitled") or play.get("_http_error"):
        return {"ok": False, "detail": "play.php returned error or NOT_ENTITLED"}
    tree = deduplicate_tree(doc.get("tree"))
    for s in tree.get("subjects", []):
        if str(s["id"]) == str(subject_id):
            for c in s.get("chapters", []):
                if str(c["id"]) == str(chapter_id):
                    for l in c.get("lessons", []):
                        if str(l["id"]) == str(lesson_id):
                            if play.get("video_url"):
                                l["video_url"] = play["video_url"]
                            if play.get("pdfs"):
                                l["pdfs"] = play["pdfs"]
                            if play.get("thumbnail"):
                                l["thumbnail"] = play["thumbnail"]
                            await flush_course_tree(server_slug, course_id, tree)
                            return {"ok": True, "play": play}
    return {"ok": False, "detail": "Lesson not found in tree"}


async def heal_broken_links_in_course(server_slug: str, course_id: str) -> dict:
    """1-Click Broken Link Auto-Healer: audits & re-fetches ONLY dead video/PDF URLs."""
    doc = await get_scanned_course(server_slug, course_id)
    server = await get_server(server_slug)
    if not doc or not doc.get("tree") or not server:
        raise ValueError("Course not scanned")
    audit = await audit_course_links(server_slug, doc["tree"])
    broken = audit.get("broken") or []
    if not broken:
        return {"checked": audit["checked"], "broken": 0, "healed": 0}

    tree = deduplicate_tree(doc["tree"])
    unique_lids = {}
    for b in broken:
        unique_lids[str(b["lesson_id"])] = (str(b["subject_id"]), str(b["chapter_id"]))

    healed = 0
    sem = asyncio.Semaphore(6)

    async def _heal(lid):
        async with sem:
            return lid, await fetch_server_play(server, course_id, lid)

    results = await asyncio.gather(*(_heal(lid) for lid in unique_lids))
    play_map = {lid: p for lid, p in results if p and not p.get("_http_error") and not p.get("_not_entitled")}

    for s in tree.get("subjects", []):
        for c in s.get("chapters", []):
            for l in c.get("lessons", []):
                lid = str(l.get("id"))
                if lid in play_map:
                    p = play_map[lid]
                    if p.get("video_url"):
                        l["video_url"] = p["video_url"]
                    if p.get("pdfs"):
                        l["pdfs"] = p["pdfs"]
                    healed += 1

    if healed:
        await flush_course_tree(server_slug, course_id, tree)
    return {"checked": audit["checked"], "broken": len(broken), "healed": healed}


async def retest_locked_courses(server_slug: str) -> dict:
    """1-Click Re-Test Locked Courses: tests 1 lesson on each locked course to see if unlocked."""
    server = await get_server(server_slug)
    if not server:
        raise ValueError("Server not found")
    courses = [c for c in await list_scanned_courses(server_slug) if c.get("locked_source")]
    unlocked = []
    for c in courses:
        cid = str(c["course_id"])
        subs = await fetch_server_paginated(server, "subjects", cid)
        if not subs:
            continue
        chaps = await fetch_server_paginated(server, "chapters", cid, subject_id=str(subs[0]["id"]))
        if not chaps:
            continue
        les = await fetch_server_paginated(server, "lessons", cid, subject_id=str(subs[0]["id"]), chapter_id=str(chaps[0]["id"]))
        if not les:
            continue
        play = await fetch_server_play(server, cid, str(les[0]["id"]))
        if play and not play.get("_not_entitled") and not play.get("_http_error") and (play.get("video_url") or play.get("pdfs")):
            await update_course_meta(server_slug, cid, {"locked_source": False})
            unlocked.append(cid)
    console_log(f"🔓 Re-tested {len(courses)} locked courses on '{server_slug}': {len(unlocked)} unlocked!")
    return {"tested": len(courses), "unlocked_count": len(unlocked), "unlocked_ids": unlocked}


# ================= BATCH TURBO SCANNER, DAILY & AUTO-RESUME =================
async def run_batch_turbo_scan(
    server_slug: str,
    course_ids: list,
    delta_only: bool = False,
    force_refresh_links: bool = False,
    mode: str = "turbo",
    time_limit_min: int = 0,
    bot_notify_cb=None,
):
    if SCAN_STATE["running"]:
        console_log("Scan already running.")
        return

    t0 = time.time()
    deadline_ts = (t0 + time_limit_min * 60) if time_limit_min > 0 else 0.0
    st = await get_settings()
    SCAN_STATE.update({
        "running": True, "paused": False, "skip_current": False, "stop_requested": False,
        "mode": mode, "speed_mode": st.get("speed_mode", "turbo"), "server_slug": server_slug,
        "done_courses": 0, "total_courses": len(course_ids), "current_course": "",
        "done_classes": 0, "total_classes": 0, "eta_str": "--:--",
        "subjects_live": [], "scan_speed_cpm": 0.0, "saved_items_live": 0,
        "time_limit_min": time_limit_min, "started_ts": t0, "detail": "Sorting by Priority...",
    })

    prio_pairs = []
    for cid in course_ids:
        doc = await get_scanned_course(server_slug, str(cid))
        prio_pairs.append((int((doc or {}).get("priority", 3)), str(cid), (doc or {}).get("title", f"Batch {cid}")))
    prio_pairs.sort(key=lambda x: x[0])

    run_id = f"{mode}_{secrets.token_hex(4)}"
    pending = [x[1] for x in prio_pairs]
    completed, summary_lines, locked_cnt = [], [], 0
    hit_limit = False

    try:
        for prio, cid, title in prio_pairs:
            SCAN_STATE["skip_current"] = False
            if SCAN_STATE["stop_requested"]:
                console_log("🛑 Scan stopped by admin.")
                break
            if deadline_ts > 0 and time.time() >= deadline_ts:
                hit_limit = True
                break

            await save_checkpoint(run_id, server_slug, pending, completed, delta_only=delta_only)
            SCAN_STATE["current_course"] = f"[P{prio}] {title}"
            try:
                res = await scan_single_course_turbo(server_slug, cid, delta_only=delta_only, force_refresh_links=force_refresh_links, deadline_ts=deadline_ts)
                if res.get("timed_out"):
                    hit_limit = True
                    break
                if res.get("locked"):
                    locked_cnt += 1
                    summary_lines.append(f"• 🔒 `{cid}` **{title[:30]}**: Auto-Skipped (Locked)")
                elif not res.get("skipped"):
                    summary_lines.append(f"• ✅ `{cid}` **{title[:30]}**: `+{len(res['new_items'])}` new, `~{len(res['updated_items'])}` upd")
            except Exception as e:
                await log_error("SCANNER", f"Failed scanning {cid}: {e}", "", server_slug, cid)

            completed.append(cid)
            if cid in pending:
                pending.remove(cid)
            SCAN_STATE["done_courses"] += 1

        if not pending and not hit_limit:
            await clear_checkpoint(run_id)
    finally:
        SCAN_STATE["running"] = False
        SCAN_STATE["paused"] = False
        SCAN_STATE["skip_current"] = False
        SCAN_STATE["detail"] = "⏱️ Paused (Time Limit)" if hit_limit else "Idle"

    dur_str = _fmt_eta(time.time() - t0)
    if bot_notify_cb:
        tag = f"⏱️ Time Limit ({time_limit_min}m)" if hit_limit else "✅ Complete"
        await bot_notify_cb(
            f"⚡ **{mode.upper()} Scan {tag}** (`{server_slug}` | `{len(completed)}/{len(prio_pairs)}` | ⏱️ `{dur_str}`)\n"
            f"🔒 Locked Auto-Skipped: `{locked_cnt}`\n\n" + ("\n".join(summary_lines[:20]) or "No new changes.")
        )


async def run_daily_auto_scan_all(bot_notify_cb=None):
    if SCAN_STATE["running"]:
        return
    st = await get_settings()
    tlim = int(st.get("daily_time_limit_min", 60))
    console_log(f"⏰ Daily Smart Delta Scan started (Time Limit: {tlim or 'Unlimited'}m)...")

    for srv in await list_servers():
        if not srv.get("enabled", True):
            continue
        slug = srv["slug"]
        try:
            await sync_server_batch_list(slug)
            courses = await list_scanned_courses(slug)
            targets = [
                c["course_id"]
                for c in courses
                if (c.get("scan_mode") in ("daily", "one_time") or c.get("daily_scan"))
                and c.get("batch_status") != "recorded"
                and not c.get("locked_source")
            ]
            if targets:
                await run_batch_turbo_scan(slug, targets, delta_only=True, force_refresh_links=False, mode="daily", time_limit_min=tlim, bot_notify_cb=bot_notify_cb)
        except Exception as e:
            await log_error("SCANNER", f"Daily scan error on {slug}: {e}", "", slug)
    await update_setting("last_daily_scan", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))


async def resume_interrupted_checkpoints(bot_notify_cb=None):
    for cp in await get_active_checkpoints():
        pending, slug = cp.get("pending_course_ids") or [], cp.get("server_slug")
        if pending and slug:
            console_log(f"🔄 Render Wake Auto-Resume on '{slug}' ({len(pending)} courses left)...")
            await clear_checkpoint(cp["_id"])
            asyncio.create_task(run_batch_turbo_scan(slug, pending, delta_only=bool(cp.get("delta_only")), mode="resumed", bot_notify_cb=bot_notify_cb))
            break


async def background_maintenance_loop(bot_notify_cb=None):
    last_daily = last_backup = None
    await asyncio.sleep(4)
    try:
        await resume_interrupted_checkpoints(bot_notify_cb)
    except Exception:
        pass
    tick = 0
    while True:
        try:
            tick += 1
            if tick % 2 == 0:
                rec = await recover_stuck_jobs()
                if rec:
                    console_log(f"🔄 Auto-recovered {rec} stuck Termux job(s).")

            st = await get_settings()
            now = datetime.datetime.now()
            today = now.strftime("%Y-%m-%d")

            # Daily Smart Delta Scan
            if st.get("daily_scan_enabled", True):
                if now.hour == int(st.get("daily_scan_hour", 2)) and now.minute == int(st.get("daily_scan_minute", 0)) and last_daily != today:
                    last_daily = today
                    asyncio.create_task(run_daily_auto_scan_all(bot_notify_cb))

            # Nightly Auto-Backup ZIP to Telegram at 03:30
            if now.hour == 3 and now.minute == 30 and last_backup != today and BOT_BACKUP_CB:
                last_backup = today
                asyncio.create_task(BOT_BACKUP_CB())
        except Exception as e:
            await log_error("SCANNER", f"Maintenance loop error: {e}")
        await asyncio.sleep(30)
