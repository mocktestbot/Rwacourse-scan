import os
import time
import asyncio
import hashlib
import secrets
import datetime
import dns.resolver
from motor.motor_asyncio import AsyncIOMotorClient
from config import (
    MONGO_URI,
    MONGO_OVERFLOW_URI,
    DB_NAME,
    LEGACY_DB_NAMES,
    OVERFLOW_THRESHOLD_MB,
    DEFAULT_CAPTION,
    ADMIN_PIN,
    STUCK_JOB_TIMEOUT_SEC,
    DEFAULT_LOCKED_ERROR_STREAK,
    RECYCLE_BIN_DAYS,
)

# DNS fallback for minimal containers / Android
try:
    if not os.path.exists("/etc/resolv.conf"):
        dns.resolver.default_resolver = dns.resolver.Resolver(configure=False)
        dns.resolver.default_resolver.nameservers = ["8.8.8.8", "1.1.1.1"]
except Exception:
    pass

primary_client = AsyncIOMotorClient(
    MONGO_URI,
    serverSelectionTimeoutMS=12000,
    maxPoolSize=30,
    minPoolSize=2,
)
primary_db = primary_client[DB_NAME]

overflow_client = AsyncIOMotorClient(MONGO_OVERFLOW_URI, serverSelectionTimeoutMS=12000) if MONGO_OVERFLOW_URI else None
overflow_db = overflow_client[DB_NAME] if overflow_client else None

# Collections
servers_col = primary_db["servers"]
scanned_col = primary_db["scanned_raw_vault"]       # PART 1: Tree (No redundant TXT stored -> 3x space!)
uploaded_col = primary_db["uploaded_channel_vault"] # PART 2: Telegram Channel msg_id / file_id
recycle_col = primary_db["recycle_bin"]             # 7-day Soft Delete Recycle Bin
thumbs_col = primary_db["thumb_cache"]
media_dedup_col = primary_db["media_dedup_cache"]   # Zero-Download Termux Dedup Cache
jobs_col = primary_db["termux_jobs"]
failed_uploads_col = primary_db["termux_failed_queue"]
workers_col = primary_db["termux_workers"]
errors_col = primary_db["error_logs"]
diffs_col = primary_db["daily_diffs"]
checkpoints_col = primary_db["scan_checkpoints"]
staff_col = primary_db["staff_users"]
audit_col = primary_db["staff_audit_logs"]          # Staff Activity Trail
vip_keys_col = primary_db["vip_access_keys"]        # Mini Website VIP Passes
uptime_col = primary_db["uptime_pings"]             # 24h Server & Proxy Uptime Strip
tokens_col = primary_db["magic_tokens"]
combos_col = primary_db["combo_batches"]
settings_col = primary_db["settings"]

scanned_overflow_col = overflow_db["scanned_raw_vault"] if overflow_db is not None else None
_LEGACY_IMPORT_RUNNING = False

# ================= FAST IN-MEMORY TTL CACHES (ZERO-LAG PANEL) =================
_DASH_CACHE = {}       # {server_slug: {"ts": float, "data": dict}}
_STORAGE_CACHE = {"ts": 0.0, "data": None}
_UPLOAD_CNT_CACHE = {} # {server_slug: {"ts": float, "data": dict}}
_TOKEN_CACHE = {}      # {tok: {"exp": float, "user": dict}}
_SETTINGS_MEM = {"ts": 0.0, "data": None}


def invalidate_fast_caches():
    _DASH_CACHE.clear()
    _UPLOAD_CNT_CACHE.clear()
    _SETTINGS_MEM["ts"] = 0.0


def now_iso() -> str:
    return datetime.datetime.utcnow().isoformat()


def course_key(server_slug: str, course_id: str) -> str:
    return f"{server_slug}::{course_id}"


def hash_pin(pin: str) -> str:
    return hashlib.sha256(f"rwa_salt_v5::{pin}".encode("utf-8")).hexdigest()


def format_duration_hm(total_sec: int) -> str:
    sec = max(0, int(total_sec or 0))
    if sec == 0:
        return "0h 0m"
    hrs = sec // 3600
    mins = (sec % 3600) // 60
    return f"{hrs}h {mins}m"


def compute_tree_stats(tree: dict) -> dict:
    if not tree or not isinstance(tree, dict):
        return {
            "subjects": 0, "chapters": 0, "classes": 0,
            "videos": 0, "pdfs": 0, "total_duration_sec": 0, "total_timing": "0h 0m",
        }
    subs = tree.get("subjects") or []
    chap_cnt = class_cnt = vid_cnt = pdf_cnt = total_sec = 0
    for s in subs:
        chaps = s.get("chapters") or []
        chap_cnt += len(chaps)
        for c in chaps:
            for l in (c.get("lessons") or []):
                class_cnt += 1
                if l.get("video_url"):
                    vid_cnt += 1
                pdf_cnt += len(l.get("pdfs") or [])
                total_sec += int(l.get("duration") or l.get("durationSeconds") or 0)
    return {
        "subjects": len(subs),
        "chapters": chap_cnt,
        "classes": class_cnt,
        "videos": vid_cnt,
        "pdfs": pdf_cnt,
        "total_duration_sec": total_sec,
        "total_timing": format_duration_hm(total_sec),
    }


def deduplicate_tree(tree: dict) -> dict:
    if not tree or not isinstance(tree, dict):
        return tree
    clean_subs = []
    seen_s = {}
    for s in (tree.get("subjects") or []):
        sid = str(s.get("id") or s.get("subject_id") or "").strip()
        if not sid:
            continue
        if sid not in seen_s:
            node_s = {
                "id": sid,
                "title": s.get("title") or "",
                "thumbnail": s.get("thumbnail") or s.get("thumbnailUrl") or "",
                "lessonCount": int(s.get("lessonCount") or 0),
                "chapters": [],
            }
            seen_s[sid] = node_s
            clean_subs.append(node_s)
        else:
            node_s = seen_s[sid]
            if s.get("title"):
                node_s["title"] = s["title"]
            if s.get("thumbnail") or s.get("thumbnailUrl"):
                node_s["thumbnail"] = s.get("thumbnail") or s.get("thumbnailUrl")
            if s.get("lessonCount"):
                node_s["lessonCount"] = max(node_s.get("lessonCount", 0), int(s["lessonCount"]))

        seen_c = {str(c["id"]): c for c in node_s["chapters"]}
        for c in (s.get("chapters") or []):
            chid = str(c.get("id") or c.get("chapter_id") or "").strip()
            if not chid:
                continue
            if chid not in seen_c:
                node_c = {
                    "id": chid,
                    "title": c.get("title") or "",
                    "lessonCount": int(c.get("lessonCount") or 0),
                    "lessons": [],
                }
                seen_c[chid] = node_c
                node_s["chapters"].append(node_c)
            else:
                node_c = seen_c[chid]
                if c.get("title"):
                    node_c["title"] = c["title"]
                if c.get("lessonCount"):
                    node_c["lessonCount"] = max(node_c.get("lessonCount", 0), int(c["lessonCount"]))

            seen_l = {str(l["id"]): l for l in node_c["lessons"]}
            for l in (c.get("lessons") or []):
                lid = str(l.get("id") or l.get("lesson_id") or "").strip()
                if not lid:
                    continue
                inc_pdfs = []
                seen_purls = set()
                for p in (l.get("pdfs") or []):
                    pu = str((p or {}).get("url") or "").strip()
                    if pu and pu not in seen_purls:
                        seen_purls.add(pu)
                        inc_pdfs.append({"title": str(p.get("title") or "").strip(), "url": pu})

                dur = int(l.get("duration") or l.get("durationSeconds") or 0)
                if lid not in seen_l:
                    node_l = {
                        "id": lid,
                        "title": l.get("title") or "",
                        "thumbnail": l.get("thumbnail") or l.get("thumbnailUrl") or "",
                        "video_url": l.get("video_url") or "",
                        "pdfs": inc_pdfs,
                        "duration": dur,
                        "added_at": l.get("added_at") or now_iso(),
                    }
                    seen_l[lid] = node_l
                    node_c["lessons"].append(node_l)
                else:
                    old_l = seen_l[lid]
                    if l.get("title"):
                        old_l["title"] = l["title"]
                    if l.get("thumbnail") or l.get("thumbnailUrl"):
                        old_l["thumbnail"] = l.get("thumbnail") or l.get("thumbnailUrl")
                    if l.get("video_url"):
                        old_l["video_url"] = l["video_url"]
                    if dur > 0:
                        old_l["duration"] = dur
                    old_purls = {p.get("url") for p in (old_l.get("pdfs") or []) if p.get("url")}
                    for p in inc_pdfs:
                        if p["url"] not in old_purls:
                            old_l.setdefault("pdfs", []).append(p)
                            old_purls.add(p["url"])

    return {
        "server_slug": tree.get("server_slug", "rwa_main"),
        "course_id": str(tree.get("course_id", "")),
        "title": tree.get("title", ""),
        "thumbnail": tree.get("thumbnail", ""),
        "subjects": clean_subs,
    }


def merge_course_trees(base_tree: dict, incoming_tree: dict) -> dict:
    if not base_tree:
        return deduplicate_tree(incoming_tree)
    if not incoming_tree:
        return deduplicate_tree(base_tree)
    combined = {
        "server_slug": incoming_tree.get("server_slug") or base_tree.get("server_slug", "rwa_main"),
        "course_id": str(incoming_tree.get("course_id") or base_tree.get("course_id", "")),
        "title": incoming_tree.get("title") or base_tree.get("title", ""),
        "thumbnail": incoming_tree.get("thumbnail") or base_tree.get("thumbnail", ""),
        "subjects": list(base_tree.get("subjects") or []) + list(incoming_tree.get("subjects") or []),
    }
    return deduplicate_tree(combined)


DEFAULT_RWA_SERVER = {
    "slug": "rwa_main",
    "name": "RWA Main Server",
    "base_url": "https://rwa.studybeepro.site",
    "adapter_type": "rwa_php",
    "enabled": True,
    "endpoints": {
        "batches": "{base_url}/batches.php",
        "subjects": "{base_url}/owned_content_api.php?type=subjects&course_id={course_id}&limit=50",
        "chapters": "{base_url}/owned_content_api.php?type=chapters&course_id={course_id}&subject_id={subject_id}&limit=50",
        "lessons": "{base_url}/owned_content_api.php?type=lessons&course_id={course_id}&subject_id={subject_id}&chapter_id={chapter_id}&limit=50",
        "play": "{base_url}/play.php?course_id={course_id}&lesson_id={lesson_id}",
    },
    "response_paths": {
        "batches_list": "batches", "batch_id": "id", "batch_title": "title", "batch_thumb": "thumbnail",
        "items_list": "data.items", "next_cursor": "data.nextCursor", "item_id": "id", "item_title": "title",
        "item_thumb": "thumbnailUrl", "video_url": "video.url", "pdfs_list": "pdfs", "pdf_title": "title",
        "pdf_url": "url", "play_thumb": "thumbnailUrl",
    },
    "headers": {
        "Origin": "https://rwa.sarkarkiiresult.online",
        "Referer": "https://rwa.sarkarkiiresult.online/",
        "Accept": "*/*",
    },
    "cookies": {},
    "backup_tokens": [],
    "extra_params": {},
    "additional_links": {"frontend_url": "https://rwa.sarkarkiiresult.online", "notes": "Default RWA server"},
    "proxy_override": "",
    "default_quality": "best",
    "created_at": now_iso(),
    "updated_at": now_iso(),
}


async def bump_mini_version():
    invalidate_fast_caches()
    try:
        await settings_col.update_one({"_id": "global"}, {"$set": {"mini_version_ts": int(time.time())}})
    except Exception:
        pass


async def init_db_defaults():
    await get_settings()
    if await servers_col.count_documents({}) == 0:
        await servers_col.insert_one(dict(DEFAULT_RWA_SERVER))
    if await staff_col.count_documents({"username": "admin"}) == 0:
        await staff_col.insert_one({
            "username": "admin", "password_hash": hash_pin(ADMIN_PIN),
            "role": "superadmin", "created_at": now_iso(),
        })
    try:
        await scanned_col.create_index([("server_slug", 1), ("pinned", -1), ("is_scanned", -1), ("priority", 1)])
        await uploaded_col.create_index([("server_slug", 1)])
        await uptime_col.create_index("ts", expireAfterSeconds=86400)
        await recycle_col.create_index("deleted_ts", expireAfterSeconds=RECYCLE_BIN_DAYS * 86400)
    except Exception:
        pass


# ================= GLOBAL SETTINGS (WITH 5s RAM CACHE) =================
async def get_settings(force_db: bool = False) -> dict:
    now = time.monotonic()
    if not force_db and _SETTINGS_MEM["data"] is not None and (now - _SETTINGS_MEM["ts"]) < 5.0:
        return dict(_SETTINGS_MEM["data"])
    doc = await settings_col.find_one({"_id": "global"})
    if not doc:
        doc = {
            "_id": "global",
            "default_media_channel": None,
            "default_thumb_channel": None,
            "student_announce_channel": None,
            "txt_archive_channel": None,
            "backup_channel": None,
            "category_channels": {},
            "auto_create_forum_topics": True,
            "saved_channels": [],
            "bot_pool": [],
            "quality": "best",
            "content_filter": "both",
            "numbering_mode": "course",
            "speed_limit_mbps": 0,
            "speed_mode": "turbo",
            "locked_error_streak": DEFAULT_LOCKED_ERROR_STREAK,
            "caption_template": DEFAULT_CAPTION,
            "delay_multiplier": 1.0,
            "cf_worker_urls": [],
            "use_cf_worker": False,
            "disabled_workers": [],
            "daily_scan_enabled": True,
            "daily_scan_hour": 2,
            "daily_scan_minute": 0,
            "daily_time_limit_min": 60,
            "recorded_inactive_days": 25,
            "last_daily_scan": None,
            "last_nightly_backup": None,
            "overflow_mongo_uri": MONGO_OVERFLOW_URI,
            "today_uploaded_bytes": 0,
            "today_date": datetime.date.today().isoformat(),
            "mini_version_ts": int(time.time()),
            "mini_notice_enabled": False,
            "mini_notice_text": "",
            "mini_maintenance_mode": False,
            "mini_maintenance_msg": "Portal update ho raha hai, kuch minute baad try karein.",
            "mini_allowed_origins": [],
            "mini_api_secret": "",
            "config_version": 1,
        }
        await settings_col.insert_one(doc)
    _SETTINGS_MEM["data"] = doc
    _SETTINGS_MEM["ts"] = now
    return dict(doc)


def normalize_proxy_url(u: str) -> str:
    s = (u or "").strip().rstrip("/")
    if not s:
        return ""
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    return s


async def update_setting(key: str, value):
    await get_settings(force_db=True)
    if key == "cf_worker_urls" and isinstance(value, list):
        value = [normalize_proxy_url(x) for x in value if str(x).strip()]
    upd = {key: value}
    if key.startswith("mini_"):
        upd["mini_version_ts"] = int(time.time())
    await settings_col.update_one({"_id": "global"}, {"$set": upd, "$inc": {"config_version": 1}})
    invalidate_fast_caches()


# ================= ATLAS M0 SAFE LEGACY IMPORTER =================
async def import_legacy_mongo_data(target_server_slug: str = "rwa_main") -> dict:
    global _LEGACY_IMPORT_RUNNING
    if _LEGACY_IMPORT_RUNNING:
        return {"scanned_dbs": [], "imported_part1": 0, "imported_part2": 0, "skipped": "already_running"}

    _LEGACY_IMPORT_RUNNING = True
    imported_p1 = imported_p2 = 0
    scanned_dbs = []

    try:
        candidate_dbs = list(LEGACY_DB_NAMES)
        try:
            for dn in await primary_client.list_database_names():
                if dn not in ("admin", "local", "config", DB_NAME) and dn not in candidate_dbs:
                    candidate_dbs.append(dn)
        except Exception:
            pass

        for db_name in candidate_dbs:
            if db_name == DB_NAME:
                continue
            try:
                old_db = primary_client[db_name]
                cols = await old_db.list_collection_names()
                if not cols:
                    continue

                if "scanned_raw_vault" in cols:
                    scanned_dbs.append(db_name)
                    old_ids = [d["_id"] async for d in old_db["scanned_raw_vault"].find({}, {"_id": 1})]
                    for oid in old_ids:
                        old_doc = await old_db["scanned_raw_vault"].find_one({"_id": oid})
                        if not old_doc:
                            continue
                        cid = str(old_doc.get("course_id") or "").strip()
                        if not cid:
                            continue
                        srv_slug = old_doc.get("server_slug") or target_server_slug
                        title = old_doc.get("title") or f"Batch {cid}"
                        thumb = old_doc.get("thumbnail") or ""
                        old_tree = old_doc.get("tree")
                        has_tree = bool(old_tree and (old_tree.get("subjects") or []))

                        ckey = course_key(srv_slug, cid)
                        existing = await get_scanned_course(srv_slug, cid)

                        if has_tree:
                            merged_tree = merge_course_trees((existing or {}).get("tree"), old_tree)
                            stats = compute_tree_stats(merged_tree)
                            is_sc = True
                        else:
                            merged_tree = (existing or {}).get("tree")
                            stats = compute_tree_stats(merged_tree) if merged_tree else (
                                old_doc.get("stats") or {"subjects": 0, "chapters": 0, "classes": 0, "videos": 0, "pdfs": 0, "total_duration_sec": 0, "total_timing": "0h 0m"}
                            )
                            is_sc = bool((existing or {}).get("is_scanned") or old_doc.get("is_scanned"))

                        col = await _pick_scanned_col_for_write(ckey)
                        ts = now_iso()
                        await col.update_one(
                            {"_id": ckey},
                            {
                                "$set": {
                                    "server_slug": srv_slug,
                                    "course_id": cid,
                                    "title": title,
                                    "thumbnail": thumb or (existing or {}).get("thumbnail", ""),
                                    "is_scanned": is_sc,
                                    "tree": merged_tree,
                                    "stats": stats,
                                    "source_tag": (existing or {}).get("source_tag") or f"Old DB ({db_name})",
                                    "updated_at": old_doc.get("updated_at") or ts,
                                },
                                "$unset": {"txt_tree": "", "txt_flat": "", "txt_content": ""},
                                "$setOnInsert": {
                                    "batch_status": old_doc.get("batch_status", "live"),
                                    "scan_mode": old_doc.get("scan_mode", "off"),
                                    "daily_scan": bool(old_doc.get("daily_scan", False)),
                                    "priority": int(old_doc.get("priority", 3)),
                                    "watchlist": bool(old_doc.get("watchlist", False)),
                                    "locked_source": False,
                                    "category": "General",
                                    "pinned": False,
                                    "access_tier": "free",
                                    "custom_rules": old_doc.get("custom_rules") or {"quality": "", "caption_template": "", "media_channel_id": None, "thumb_channel_id": None, "subject_topics": {}},
                                    "skips": old_doc.get("skips") or {"course": False, "subjects": [], "chapters": [], "lessons": [], "videos": [], "pdfs": []},
                                    "last_new_class_at": old_doc.get("last_new_class_at") or ts,
                                    "created_at": old_doc.get("created_at") or ts,
                                },
                            },
                            upsert=True,
                        )
                        imported_p1 += 1

                for up_cname in ("uploaded_channel_vault", "courses"):
                    if up_cname not in cols:
                        continue
                    up_ids = [d["_id"] async for d in old_db[up_cname].find({}, {"_id": 1})]
                    for uid in up_ids:
                        udoc = await old_db[up_cname].find_one({"_id": uid})
                        if not udoc:
                            continue
                        cid = str(udoc.get("course_id") or "").strip()
                        if not cid:
                            continue
                        srv_slug = udoc.get("server_slug") or target_server_slug
                        ckey = course_key(srv_slug, cid)
                        if not await uploaded_col.find_one({"_id": ckey}, {"_id": 1}):
                            new_u = dict(udoc)
                            new_u["_id"] = ckey
                            new_u["server_slug"] = srv_slug
                            new_u["course_id"] = cid
                            await uploaded_col.insert_one(new_u)
                            imported_p2 += 1
            except Exception as e:
                await log_error("SCANNER", f"Legacy import warning ({db_name}): {e}")

        await deduplicate_and_recount(target_server_slug)
        if imported_p1 or imported_p2:
            await bump_mini_version()
        return {"scanned_dbs": scanned_dbs, "imported_part1": imported_p1, "imported_part2": imported_p2}
    finally:
        _LEGACY_IMPORT_RUNNING = False


async def deduplicate_and_recount(default_server_slug: str = "rwa_main") -> dict:
    cleaned = stripped = 0
    for col in ([scanned_col, scanned_overflow_col] if scanned_overflow_col is not None else [scanned_col]):
        ids = [d["_id"] async for d in col.find({}, {"_id": 1})]
        for oid in ids:
            d = await col.find_one({"_id": oid})
            if not d:
                continue
            tree = d.get("tree")
            upd = {}
            unset = {}
            if d.get("txt_tree") or d.get("txt_flat") or d.get("txt_content"):
                unset = {"txt_tree": "", "txt_flat": "", "txt_content": ""}
                stripped += 1
            if not d.get("server_slug"):
                upd["server_slug"] = default_server_slug
            if not d.get("source_tag"):
                upd["source_tag"] = "New DB"
            if tree and isinstance(tree, dict):
                clean_t = deduplicate_tree(tree)
                st = compute_tree_stats(clean_t)
                upd["tree"] = clean_t
                upd["stats"] = st
                if st["subjects"] > 0 or st["classes"] > 0:
                    upd["is_scanned"] = True
                cleaned += 1
            if upd or unset:
                op = {}
                if upd:
                    op["$set"] = upd
                if unset:
                    op["$unset"] = unset
                await col.update_one({"_id": oid}, op)
    await bump_mini_version()
    return {"recounted_courses": cleaned, "txt_bloat_cleaned": stripped}


# ================= MULTI-SERVER CRUD =================
async def list_servers() -> list:
    res = []
    async for doc in servers_col.find({}).sort("name", 1):
        doc.pop("_id", None)
        res.append(doc)
    return res


async def get_server(slug: str):
    doc = await servers_col.find_one({"slug": slug})
    if doc:
        doc.pop("_id", None)
    return doc


async def upsert_server(server_data: dict) -> dict:
    slug = server_data["slug"].strip().lower().replace(" ", "_")
    server_data["slug"] = slug
    server_data["updated_at"] = now_iso()
    server_data.setdefault("created_at", now_iso())
    server_data.setdefault("enabled", True)
    server_data.setdefault("headers", {})
    server_data.setdefault("cookies", {})
    server_data.setdefault("backup_tokens", [])
    server_data.setdefault("extra_params", {})
    server_data.setdefault("additional_links", {})
    server_data.setdefault("endpoints", {})
    server_data.setdefault("response_paths", dict(DEFAULT_RWA_SERVER["response_paths"]))
    if server_data.get("proxy_override"):
        server_data["proxy_override"] = normalize_proxy_url(server_data["proxy_override"])
    await servers_col.update_one({"slug": slug}, {"$set": server_data}, upsert=True)
    invalidate_fast_caches()
    return await get_server(slug)


async def delete_server(slug: str) -> bool:
    ok = (await servers_col.delete_one({"slug": slug})).deleted_count > 0
    invalidate_fast_caches()
    return ok


# ================= ERROR LOGS, STAFF AUDIT & 24H UPTIME =================
async def log_error(source: str, message: str, details: str = "", server_slug: str = "", course_id: str = ""):
    try:
        await errors_col.insert_one({
            "source": source, "server_slug": server_slug,
            "course_id": str(course_id) if course_id else "",
            "message": str(message)[:500], "details": str(details)[:2500], "created_at": now_iso(),
        })
        cnt = await errors_col.estimated_document_count()
        if cnt > 1000:
            old_ids = [d["_id"] async for d in errors_col.find({}, {"_id": 1}).sort("created_at", 1).limit(cnt - 1000)]
            if old_ids:
                await errors_col.delete_many({"_id": {"$in": old_ids}})
    except Exception:
        pass


async def get_error_logs(source: str = None, limit: int = 60) -> list:
    q = {"source": source} if source and source != "ALL" else {}
    res = []
    async for d in errors_col.find(q).sort("created_at", -1).limit(limit):
        d["id"] = str(d.pop("_id"))
        res.append(d)
    return res


async def clear_error_logs():
    await errors_col.delete_many({})
    invalidate_fast_caches()


async def log_staff_activity(username: str, action: str, target: str = ""):
    try:
        await audit_col.insert_one({
            "username": username, "action": action, "target": str(target)[:200], "created_at": now_iso(),
        })
    except Exception:
        pass


async def list_staff_activity(limit: int = 50) -> list:
    res = []
    async for d in audit_col.find({}).sort("created_at", -1).limit(limit):
        d["id"] = str(d.pop("_id"))
        res.append(d)
    return res


async def record_uptime_ping(target_type: str, target_id: str, ok: bool, latency_ms: int):
    try:
        await uptime_col.insert_one({
            "type": target_type, "target": target_id, "ok": bool(ok),
            "ms": int(latency_ms), "ts": datetime.datetime.utcnow(),
        })
    except Exception:
        pass


async def get_uptime_strips() -> dict:
    since = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
    grouped = {}
    async for d in uptime_col.find({"ts": {"$gte": since}}).sort("ts", 1):
        key = f"{d['type']}::{d['target']}"
        grouped.setdefault(key, {"type": d["type"], "target": d["target"], "pings": []})
        grouped[key]["pings"].append({"ok": d["ok"], "ms": d["ms"]})
    out = []
    for item in grouped.values():
        pings = item["pings"][-24:]
        ok_cnt = sum(1 for p in pings if p["ok"])
        avg_ms = int(sum(p["ms"] for p in pings) / max(len(pings), 1))
        out.append({
            "type": item["type"], "target": item["target"],
            "uptime_pct": round((ok_cnt / max(len(pings), 1)) * 100, 1),
            "avg_ms": avg_ms,
            "strip": [p["ok"] for p in pings],
        })
    return {"items": out}


# ================= STORAGE METER (60s RAM CACHE -> ZERO LAG) =================
async def get_mongo_storage_mb(force: bool = False) -> dict:
    now = time.monotonic()
    if not force and _STORAGE_CACHE["data"] is not None and (now - _STORAGE_CACHE["ts"]) < 60.0:
        return _STORAGE_CACHE["data"]
    p_mb = o_mb = 0.0
    try:
        st = await primary_db.command("dbStats")
        p_mb = round((st.get("dataSize", 0) + st.get("indexSize", 0)) / (1024 * 1024), 2)
    except Exception:
        pass
    if overflow_db is not None:
        try:
            st2 = await overflow_db.command("dbStats")
            o_mb = round((st2.get("dataSize", 0) + st2.get("indexSize", 0)) / (1024 * 1024), 2)
        except Exception:
            pass
    res = {
        "primary_mb": p_mb, "primary_limit_mb": 512, "primary_pct": round((p_mb / 512.0) * 100, 1),
        "overflow_configured": overflow_db is not None, "overflow_mb": o_mb, "warning_80pct": p_mb >= 409.6,
    }
    _STORAGE_CACHE["data"] = res
    _STORAGE_CACHE["ts"] = now
    return res


async def _pick_scanned_col_for_write(ckey: str):
    if scanned_overflow_col is not None:
        if await scanned_overflow_col.find_one({"_id": ckey}, {"_id": 1}):
            return scanned_overflow_col
        if not await scanned_col.find_one({"_id": ckey}, {"_id": 1}):
            if (await get_mongo_storage_mb())["primary_mb"] >= OVERFLOW_THRESHOLD_MB:
                return scanned_overflow_col
    return scanned_col


# ================= PART 1: SCANNED COURSES + SINGLE-QUERY UPLOAD COUNTS =================
async def get_scanned_course(server_slug: str, course_id: str):
    ckey = course_key(server_slug, course_id)
    doc = await scanned_col.find_one({"_id": ckey})
    if not doc and scanned_overflow_col is not None:
        doc = await scanned_overflow_col.find_one({"_id": ckey})
    return doc


async def list_scanned_courses(server_slug: str = None, only_scanned: bool = False) -> list:
    q = {}
    if server_slug and server_slug != "ALL":
        q["server_slug"] = server_slug
    if only_scanned:
        q["is_scanned"] = True
    proj = {"tree": 0, "txt_tree": 0, "txt_flat": 0, "txt_content": 0}
    results, seen = [], set()
    for col in ([scanned_col, scanned_overflow_col] if scanned_overflow_col is not None else [scanned_col]):
        async for doc in col.find(q, proj).sort([("pinned", -1), ("is_scanned", -1), ("priority", 1), ("updated_at", -1)]):
            if doc["_id"] not in seen:
                seen.add(doc["_id"])
                results.append(doc)
    return results


async def get_all_uploaded_counts(server_slug: str = None) -> dict:
    """
    HUGE SPEEDUP: Replaces 150+ sequential MongoDB queries with ONE single aggregation (~15ms)!
    Returns {"rwa_main::1837": 42, ...}
    """
    cache_key = server_slug or "ALL"
    now = time.monotonic()
    hit = _UPLOAD_CNT_CACHE.get(cache_key)
    if hit and (now - hit["ts"]) < 20.0:
        return hit["data"]

    match_q = {"server_slug": server_slug} if server_slug and server_slug != "ALL" else {}
    pipeline = [
        {"$match": match_q},
        {"$project": {
            "cnt": {
                "$reduce": {
                    "input": {"$ifNull": ["$subjects", []]},
                    "initialValue": 0,
                    "in": {
                        "$add": [
                            "$$value",
                            {
                                "$reduce": {
                                    "input": {"$ifNull": ["$$this.chapters", []]},
                                    "initialValue": 0,
                                    "in": {"$add": ["$$value", {"$size": {"$ifNull": ["$$this.lessons", []]}}]},
                                }
                            },
                        ]
                    },
                }
            }
        }},
    ]
    out = {}
    try:
        async for row in uploaded_col.aggregate(pipeline):
            out[row["_id"]] = int(row.get("cnt") or 0)
    except Exception:
        pass
    _UPLOAD_CNT_CACHE[cache_key] = {"ts": now, "data": out}
    return out


async def register_batch_stub(server_slug: str, course_id: str, title: str, thumbnail: str) -> bool:
    ckey = course_key(server_slug, course_id)
    existing = await get_scanned_course(server_slug, course_id)
    if existing:
        upd = {}
        if title and existing.get("title") != title:
            upd["title"] = title
        if thumbnail and not existing.get("thumbnail"):
            upd["thumbnail"] = thumbnail
        if upd:
            col = await _pick_scanned_col_for_write(ckey)
            await col.update_one({"_id": ckey}, {"$set": upd})
        return False

    col = await _pick_scanned_col_for_write(ckey)
    ts = now_iso()
    await col.insert_one({
        "_id": ckey, "server_slug": server_slug, "course_id": str(course_id),
        "title": title, "thumbnail": thumbnail, "is_scanned": False,
        "source_tag": "New DB", "batch_status": "live", "scan_mode": "off",
        "daily_scan": False, "priority": 3, "watchlist": False,
        "locked_source": False, "category": "General", "pinned": False, "access_tier": "free",
        "custom_rules": {"quality": "", "caption_template": "", "media_channel_id": None, "thumb_channel_id": None, "subject_topics": {}},
        "skips": {"course": False, "subjects": [], "chapters": [], "lessons": [], "videos": [], "pdfs": []},
        "stats": {"subjects": 0, "chapters": 0, "classes": 0, "videos": 0, "pdfs": 0, "total_duration_sec": 0, "total_timing": "0h 0m"},
        "tree": {"server_slug": server_slug, "course_id": str(course_id), "title": title, "thumbnail": thumbnail, "subjects": []},
        "last_new_class_at": ts, "created_at": ts, "updated_at": ts,
    })
    invalidate_fast_caches()
    return True


async def flush_course_tree(server_slug: str, course_id: str, tree: dict, title: str = "", thumbnail: str = "") -> dict:
    ckey = course_key(server_slug, course_id)
    col = await _pick_scanned_col_for_write(ckey)
    clean_t = deduplicate_tree(tree)
    stats = compute_tree_stats(clean_t)
    ts = now_iso()
    upd = {
        "server_slug": server_slug,
        "course_id": str(course_id),
        "tree": clean_t,
        "stats": stats,
        "is_scanned": bool(stats["subjects"] > 0 or stats["classes"] > 0),
        "updated_at": ts,
    }
    if title or clean_t.get("title"):
        upd["title"] = title or clean_t.get("title")
    if thumbnail or clean_t.get("thumbnail"):
        upd["thumbnail"] = thumbnail or clean_t.get("thumbnail")

    await col.update_one(
        {"_id": ckey},
        {
            "$set": upd,
            "$unset": {"txt_tree": "", "txt_flat": "", "txt_content": ""},
            "$setOnInsert": {
                "source_tag": "New DB", "batch_status": "live", "scan_mode": "off",
                "daily_scan": False, "priority": 3, "watchlist": False,
                "locked_source": False, "category": "General", "pinned": False, "access_tier": "free",
                "custom_rules": {"quality": "", "caption_template": "", "media_channel_id": None, "thumb_channel_id": None, "subject_topics": {}},
                "skips": {"course": False, "subjects": [], "chapters": [], "lessons": [], "videos": [], "pdfs": []},
                "last_new_class_at": ts, "created_at": ts,
            },
        },
        upsert=True,
    )
    await bump_mini_version()
    return stats


async def update_course_meta(server_slug: str, course_id: str, updates: dict):
    ckey = course_key(server_slug, course_id)
    col = await _pick_scanned_col_for_write(ckey)
    if "scan_mode" in updates:
        updates["daily_scan"] = (updates["scan_mode"] == "daily")
    elif "daily_scan" in updates and "scan_mode" not in updates:
        updates["scan_mode"] = "daily" if updates["daily_scan"] else "off"
    if updates.get("batch_status") == "recorded" and "scan_mode" not in updates:
        updates["scan_mode"] = "off"
        updates["daily_scan"] = False
    updates["updated_at"] = now_iso()
    await col.update_one({"_id": ckey}, {"$set": updates})
    await bump_mini_version()


# ================= SOFT DELETE & 7-DAY RECYCLE BIN =================
async def soft_delete_course(server_slug: str, course_id: str, also_delete_part2: bool = False, actor: str = "admin") -> bool:
    ckey = course_key(server_slug, course_id)
    doc = await get_scanned_course(server_slug, course_id)
    if not doc:
        return False
    p2 = await uploaded_col.find_one({"_id": ckey}) if also_delete_part2 else None
    await recycle_col.update_one(
        {"_id": ckey},
        {"$set": {
            "server_slug": server_slug, "course_id": str(course_id),
            "title": doc.get("title", course_id), "stats": doc.get("stats", {}),
            "part1_doc": doc, "part2_doc": p2,
            "deleted_by": actor, "deleted_at": now_iso(), "deleted_ts": datetime.datetime.utcnow(),
        }},
        upsert=True,
    )
    await scanned_col.delete_one({"_id": ckey})
    if scanned_overflow_col is not None:
        await scanned_overflow_col.delete_one({"_id": ckey})
    if also_delete_part2:
        await uploaded_col.delete_one({"_id": ckey})
    await log_staff_activity(actor, "SOFT_DELETE_COURSE", f"{server_slug}::{course_id} ({doc.get('title','')[:40]})")
    await bump_mini_version()
    return True


async def list_recycle_bin() -> list:
    res = []
    async for d in recycle_col.find({}, {"part1_doc": 0, "part2_doc": 0}).sort("deleted_at", -1):
        d["key"] = d.pop("_id")
        d.pop("deleted_ts", None)
        res.append(d)
    return res


async def restore_from_recycle_bin(ckey: str, actor: str = "admin") -> bool:
    rec = await recycle_col.find_one({"_id": ckey})
    if not rec:
        return False
    if rec.get("part1_doc"):
        col = await _pick_scanned_col_for_write(ckey)
        await col.replace_one({"_id": ckey}, rec["part1_doc"], upsert=True)
    if rec.get("part2_doc"):
        await uploaded_col.replace_one({"_id": ckey}, rec["part2_doc"], upsert=True)
    await recycle_col.delete_one({"_id": ckey})
    await log_staff_activity(actor, "RESTORE_COURSE", ckey)
    await bump_mini_version()
    return True


async def purge_recycle_bin(ckey: str = None, actor: str = "admin") -> int:
    if ckey:
        r = await recycle_col.delete_one({"_id": ckey})
        await log_staff_activity(actor, "PURGE_COURSE", ckey)
        invalidate_fast_caches()
        return r.deleted_count
    r = await recycle_col.delete_many({})
    await log_staff_activity(actor, "PURGE_ALL_BIN", f"{r.deleted_count} items")
    invalidate_fast_caches()
    return r.deleted_count


# ================= COURSE MIRROR EDIT + MANUAL ADD =================
async def edit_mirror_node(server_slug: str, course_id: str, level: str, payload: dict, actor: str = "admin") -> dict:
    doc = await get_scanned_course(server_slug, course_id)
    if not doc:
        raise ValueError("Course not found")
    tree = doc.get("tree") or {"server_slug": server_slug, "course_id": str(course_id), "title": doc.get("title", ""), "thumbnail": doc.get("thumbnail", ""), "subjects": []}
    action = payload.get("action", "edit")

    if level == "course":
        if payload.get("title"):
            tree["title"] = payload["title"].strip()
        if "thumbnail" in payload:
            tree["thumbnail"] = (payload.get("thumbnail") or "").strip()
    elif level == "subject":
        sid = str(payload.get("subject_id", ""))
        if action == "delete":
            tree["subjects"] = [s for s in tree.get("subjects", []) if str(s.get("id")) != sid]
        else:
            s = next((x for x in tree.get("subjects", []) if str(x.get("id")) == sid), None)
            if s:
                if payload.get("title"):
                    s["title"] = payload["title"].strip()
                if "thumbnail" in payload:
                    s["thumbnail"] = (payload.get("thumbnail") or "").strip()
    elif level == "chapter":
        sid, chid = str(payload.get("subject_id", "")), str(payload.get("chapter_id", ""))
        s = next((x for x in tree.get("subjects", []) if str(x.get("id")) == sid), None)
        if s:
            if action == "delete":
                s["chapters"] = [c for c in s.get("chapters", []) if str(c.get("id")) != chid]
            else:
                c = next((x for x in s.get("chapters", []) if str(x.get("id")) == chid), None)
                if c and payload.get("title"):
                    c["title"] = payload["title"].strip()
    elif level == "lesson":
        sid, chid, lid = str(payload.get("subject_id", "")), str(payload.get("chapter_id", "")), str(payload.get("lesson_id", ""))
        s = next((x for x in tree.get("subjects", []) if str(x.get("id")) == sid), None)
        c = next((x for x in (s or {}).get("chapters", []) if str(x.get("id")) == chid), None)
        if c:
            if action == "delete":
                c["lessons"] = [l for l in c.get("lessons", []) if str(l.get("id")) != lid]
            else:
                l = next((x for x in c.get("lessons", []) if str(x.get("id")) == lid), None)
                if l:
                    if payload.get("title"):
                        l["title"] = payload["title"].strip()
                    if "video_url" in payload:
                        l["video_url"] = (payload.get("video_url") or "").strip()
                    if "thumbnail" in payload:
                        l["thumbnail"] = (payload.get("thumbnail") or "").strip()
                    if "duration" in payload:
                        l["duration"] = int(payload.get("duration") or 0)
                    if "pdfs" in payload and isinstance(payload["pdfs"], list):
                        l["pdfs"] = [{"title": str(p.get("title", "")).strip(), "url": str(p.get("url", "")).strip()} for p in payload["pdfs"] if str(p.get("url", "")).strip()]

    stats = await flush_course_tree(server_slug, course_id, tree, title=tree.get("title", ""), thumbnail=tree.get("thumbnail", ""))
    await log_staff_activity(actor, f"{action.upper()}_{level.upper()}", f"{server_slug}::{course_id}")
    return stats


async def add_mirror_node(server_slug: str, course_id: str, level: str, payload: dict, actor: str = "admin") -> dict:
    doc = await get_scanned_course(server_slug, course_id)
    if not doc:
        raise ValueError("Course not found")
    tree = doc.get("tree") or {"server_slug": server_slug, "course_id": str(course_id), "title": doc.get("title", ""), "thumbnail": doc.get("thumbnail", ""), "subjects": []}
    tree.setdefault("subjects", [])
    gen_id = f"m_{secrets.token_hex(4)}"

    if level == "subject":
        tree["subjects"].append({"id": gen_id, "title": (payload.get("title") or "New Subject").strip(), "thumbnail": (payload.get("thumbnail") or "").strip(), "chapters": []})
    elif level == "chapter":
        sid = str(payload.get("subject_id", ""))
        s = next((x for x in tree["subjects"] if str(x.get("id")) == sid), None)
        if not s:
            raise ValueError("Subject not found")
        s.setdefault("chapters", []).append({"id": gen_id, "title": (payload.get("title") or "New Topic").strip(), "lessons": []})
    elif level == "lesson":
        sid, chid = str(payload.get("subject_id", "")), str(payload.get("chapter_id", ""))
        s = next((x for x in tree["subjects"] if str(x.get("id")) == sid), None)
        c = next((x for x in (s or {}).get("chapters", []) if str(x.get("id")) == chid), None)
        if not c:
            raise ValueError("Topic not found")
        pdfs = []
        if payload.get("pdf_url"):
            pdfs.append({"title": (payload.get("pdf_title") or payload.get("title") or "Class Notes").strip(), "url": payload["pdf_url"].strip()})
        if isinstance(payload.get("pdfs"), list):
            pdfs.extend(payload["pdfs"])
        c.setdefault("lessons", []).append({
            "id": gen_id, "title": (payload.get("title") or "New Class").strip(),
            "thumbnail": (payload.get("thumbnail") or "").strip(), "video_url": (payload.get("video_url") or "").strip(),
            "pdfs": pdfs, "duration": int(payload.get("duration") or 0), "added_at": now_iso(),
        })

    stats = await flush_course_tree(server_slug, course_id, tree)
    await log_staff_activity(actor, f"ADD_{level.upper()}", f"{server_slug}::{course_id} -> {payload.get('title','')[:40]}")
    return stats


async def set_subject_topic_mapping(server_slug: str, course_id: str, subject_id: str, topic_thread_id):
    doc = await get_scanned_course(server_slug, course_id)
    if not doc:
        return {}
    rules = doc.get("custom_rules") or {}
    topics = dict(rules.get("subject_topics") or {})
    if topic_thread_id in (None, "", 0, "0"):
        topics.pop(str(subject_id), None)
    else:
        topics[str(subject_id)] = int(topic_thread_id)
    rules["subject_topics"] = topics
    await update_course_meta(server_slug, course_id, {"custom_rules": rules})
    return topics


async def toggle_granular_skip(server_slug: str, course_id: str, scope: str, item_id: str = None) -> dict:
    doc = await get_scanned_course(server_slug, course_id)
    if not doc:
        return {}
    skips = doc.get("skips") or {"course": False, "subjects": [], "chapters": [], "lessons": [], "videos": [], "pdfs": []}
    if scope == "course":
        skips["course"] = not skips.get("course", False)
    elif scope in ("subjects", "chapters", "lessons", "videos", "pdfs") and item_id is not None:
        arr = [str(x) for x in skips.get(scope, [])]
        sid = str(item_id)
        arr.remove(sid) if sid in arr else arr.append(sid)
        skips[scope] = arr
    await update_course_meta(server_slug, course_id, {"skips": skips})
    return skips


async def record_course_diff_and_status(server_slug: str, course_id: str, title: str, new_items: list, updated_items: list):
    doc = await get_scanned_course(server_slug, course_id) or {}
    ts = now_iso()
    st = await get_settings()
    inactive_days = int(st.get("recorded_inactive_days", 25))
    last_new_at = doc.get("last_new_class_at") or ts
    batch_status = doc.get("batch_status") or "live"
    scan_mode = doc.get("scan_mode") or ("daily" if doc.get("daily_scan") else "off")

    if new_items or updated_items:
        last_new_at = ts
        batch_status = "live"
    else:
        try:
            if (datetime.datetime.utcnow() - datetime.datetime.fromisoformat(last_new_at)).days >= inactive_days:
                batch_status = "recorded"
                if scan_mode == "daily":
                    scan_mode = "off"
        except Exception:
            pass

    if scan_mode == "one_time":
        scan_mode = "off"

    await update_course_meta(server_slug, course_id, {
        "batch_status": batch_status, "scan_mode": scan_mode, "last_new_class_at": last_new_at, "locked_source": False,
    })

    if new_items or updated_items:
        await diffs_col.insert_one({
            "server_slug": server_slug, "course_id": str(course_id), "title": title,
            "new_count": len(new_items), "updated_count": len(updated_items),
            "samples": [
                {"title": l.get("title", "")[:70], "lesson_id": str(l.get("id", "")), "subject": s.get("title", "")[:40], "has_video": bool(l.get("video_url")), "pdf_count": len(l.get("pdfs") or [])}
                for s, _, l in (new_items + updated_items)[:15]
            ],
            "created_at": ts,
        })


async def get_recent_diffs(limit: int = 25) -> list:
    res = []
    async for d in diffs_col.find({}).sort("created_at", -1).limit(limit):
        d["id"] = str(d.pop("_id"))
        res.append(d)
    return res


# ================= GLOBAL CROSS-COURSE SEARCH & LATEST CLASSES FEED =================
async def global_search_vault(query: str, server_slug: str = "ALL", limit: int = 35, public_only: bool = False) -> list:
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    filt = {"is_scanned": True}
    if server_slug and server_slug != "ALL":
        filt["server_slug"] = server_slug
    results = []
    for col in ([scanned_col, scanned_overflow_col] if scanned_overflow_col is not None else [scanned_col]):
        ids = [d["_id"] async for d in col.find(filt, {"_id": 1})]
        for oid in ids:
            if len(results) >= limit:
                return results
            d = await col.find_one({"_id": oid})
            if not d:
                continue
            skips = d.get("skips") or {}
            if public_only and (skips.get("course") or d.get("access_tier") == "vip"):
                continue
            tree = d.get("tree") or {}
            cname = d.get("title", "")
            slug, cid = d.get("server_slug", "rwa_main"), d.get("course_id", "")
            for s in (tree.get("subjects") or []):
                stitle = s.get("title", "")
                for c in (s.get("chapters") or []):
                    ctitle = c.get("title", "")
                    for l in (c.get("lessons") or []):
                        ltitle = l.get("title", "")
                        if q in ltitle.lower() or q in ctitle.lower() or q in stitle.lower() or q in cname.lower():
                            results.append({
                                "server_slug": slug, "course_id": cid, "course_title": cname,
                                "subject": stitle, "topic": ctitle, "lesson_id": str(l.get("id", "")),
                                "title": ltitle, "video_url": l.get("video_url", ""),
                                "pdfs": l.get("pdfs") or [], "duration": int(l.get("duration") or 0),
                            })
                            if len(results) >= limit:
                                return results
    return results


async def get_latest_added_classes(limit: int = 25) -> list:
    items = []
    async for d in diffs_col.find({}).sort("created_at", -1).limit(15):
        for s in (d.get("samples") or []):
            if isinstance(s, dict):
                items.append({
                    "server_slug": d.get("server_slug", "rwa_main"),
                    "course_id": str(d.get("course_id", "")),
                    "course_title": d.get("title", ""),
                    "subject": s.get("subject", ""),
                    "lesson_id": s.get("lesson_id", ""),
                    "title": s.get("title", ""),
                    "has_video": s.get("has_video", True),
                    "pdf_count": s.get("pdf_count", 0),
                    "created_at": d.get("created_at", ""),
                })
                if len(items) >= limit:
                    return items
    return items


# ================= VIP ACCESS KEYS =================
async def create_vip_key(days: int = 30, note: str = "", created_by: str = "admin") -> dict:
    code = f"RWA-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
    exp = time.time() + (max(1, int(days)) * 86400)
    doc = {
        "_id": code, "code": code, "days": int(days), "note": note[:80],
        "active": True, "expires_at": exp, "expires_iso": datetime.datetime.utcfromtimestamp(exp).isoformat(),
        "created_by": created_by, "created_at": now_iso(),
    }
    await vip_keys_col.insert_one(doc)
    await log_staff_activity(created_by, "CREATE_VIP_KEY", f"{code} ({days}d)")
    return doc


async def verify_vip_key(code: str) -> bool:
    if not code:
        return False
    doc = await vip_keys_col.find_one({"_id": code.strip().upper(), "active": True})
    return bool(doc and time.time() <= float(doc.get("expires_at", 0)))


async def list_vip_keys() -> list:
    res, now_t = [], time.time()
    async for d in vip_keys_col.find({}).sort("created_at", -1).limit(60):
        d["expired"] = now_t > float(d.get("expires_at", 0))
        d.pop("_id", None)
        res.append(d)
    return res


async def revoke_vip_key(code: str, actor: str = "admin") -> bool:
    r = await vip_keys_col.delete_one({"_id": code.strip().upper()})
    await log_staff_activity(actor, "REVOKE_VIP_KEY", code)
    return r.deleted_count > 0


# ================= PART 2, TERMUX JOBS, STAFF & ULTRA-FAST DASHBOARD STATS =================
async def get_uploaded_course(server_slug: str, course_id: str):
    return await uploaded_col.find_one({"_id": course_key(server_slug, course_id)})


async def get_uploaded_lesson_map(server_slug: str, course_id: str) -> dict:
    doc = await get_uploaded_course(server_slug, course_id)
    out = {}
    if not doc:
        return out
    for s in doc.get("subjects", []):
        for c in s.get("chapters", []):
            for l in c.get("lessons", []):
                out[str(l.get("lesson_id"))] = {"has_video": bool(l.get("video")), "pdf_count": len(l.get("pdfs") or []), "video": l.get("video"), "pdfs": l.get("pdfs") or []}
    return out


async def set_course_channels(server_slug: str, course_id: str, title: str, media_id: int, thumb_id: int):
    ckey = course_key(server_slug, course_id)
    await uploaded_col.update_one(
        {"_id": ckey},
        {"$set": {"server_slug": server_slug, "course_id": str(course_id), "title": title, "channels": {"media_channel_id": media_id, "thumb_channel_id": thumb_id}, "updated_at": now_iso()}, "$setOnInsert": {"course_thumb": None, "index_msg_id": None, "subjects": []}},
        upsert=True,
    )
    p1 = await get_scanned_course(server_slug, course_id)
    if p1:
        rules = p1.get("custom_rules") or {}
        rules["media_channel_id"] = media_id
        rules["thumb_channel_id"] = thumb_id
        await update_course_meta(server_slug, course_id, {"custom_rules": rules})


async def enqueue_termux_job(server_slug: str, course_id: str, title: str, job_type: str = "upload_course", quality: str = "best", content_filter: str = "both", tasks: list = None, extra: dict = None) -> str:
    jid = secrets.token_hex(6)
    await jobs_col.insert_one({
        "_id": jid, "server_slug": server_slug, "course_id": str(course_id), "title": title,
        "job_type": job_type, "quality": quality, "content_filter": content_filter,
        "tasks": tasks, "extra": extra or {}, "status": "queued", "worker_id": None,
        "progress": {"current": 0, "total": 0, "pct": 0, "stage": "Waiting for Termux...", "dl_speed": "0 MB/s", "up_speed": "0 MB/s", "eta": "--:--"},
        "control": {"pause": False, "skip": False, "cancel": False, "quality_override": ""},
        "created_at": now_iso(), "updated_at": now_iso(),
    })
    invalidate_fast_caches()
    return jid


async def list_termux_jobs(limit: int = 35) -> list:
    res = []
    async for d in jobs_col.find({}).sort("created_at", -1).limit(limit):
        d["id"] = d.pop("_id")
        res.append(d)
    return res


async def update_job_control(job_id: str, field: str, value):
    await jobs_col.update_one({"_id": job_id}, {"$set": {f"control.{field}": value, "updated_at": now_iso()}})


async def list_failed_uploads(limit: int = 80) -> list:
    res = []
    async for d in failed_uploads_col.find({}).sort("created_at", -1).limit(limit):
        d["id"] = str(d.pop("_id"))
        res.append(d)
    return res


async def retry_all_failed_uploads() -> int:
    grouped, ids = {}, []
    async for d in failed_uploads_col.find({}):
        ids.append(d["_id"])
        key = (d.get("server_slug", "rwa_main"), str(d.get("course_id", "")), d.get("course_title", "Retry Batch"))
        grouped.setdefault(key, []).append((d["sub"], d["chap"], d["les"]))
    cnt = 0
    for (slug, cid, title), tasks in grouped.items():
        await enqueue_termux_job(slug, cid, f"[RETRY] {title}", job_type="upload_tasks", quality="best", tasks=tasks)
        cnt += len(tasks)
    if ids:
        await failed_uploads_col.delete_many({"_id": {"$in": ids}})
    invalidate_fast_caches()
    return cnt


async def list_workers() -> list:
    res, now_ts = [], time.time()
    async for w in workers_col.find({}):
        w["id"] = w.pop("_id")
        w["online"] = (now_ts - float(w.get("last_heartbeat_ts", 0))) < 45
        res.append(w)
    return res


async def send_worker_command(worker_id: str, command: str, payload: dict = None):
    await workers_col.update_one({"_id": worker_id}, {"$push": {"pending_commands": {"cmd": command, "payload": payload or {}, "ts": now_iso()}}})


async def recover_stuck_jobs() -> int:
    workers = {w["id"]: w for w in await list_workers()}
    now_ts, recovered = time.time(), 0
    async for job in jobs_col.find({"status": "running"}):
        w = workers.get(job.get("worker_id"))
        if (now_ts - (float(w.get("last_heartbeat_ts", 0)) if w else 0)) > STUCK_JOB_TIMEOUT_SEC:
            await jobs_col.update_one({"_id": job["_id"]}, {"$set": {"status": "queued", "worker_id": None, "progress.stage": "🔄 Auto-recovered", "updated_at": now_iso()}})
            recovered += 1
    return recovered


async def save_checkpoint(run_id: str, server_slug: str, pending_ids: list, completed_ids: list, delta_only: bool = False):
    await checkpoints_col.update_one(
        {"_id": run_id},
        {"$set": {"server_slug": server_slug, "pending_course_ids": pending_ids, "completed_ids": completed_ids, "delta_only": bool(delta_only), "updated_at": now_iso()}},
        upsert=True,
    )


async def clear_checkpoint(run_id: str):
    await checkpoints_col.delete_one({"_id": run_id})


async def get_active_checkpoints() -> list:
    return [d async for d in checkpoints_col.find({})]


async def verify_staff_login(username: str, password: str):
    u = await staff_col.find_one({"username": username.strip().lower()})
    if u and u.get("password_hash") == hash_pin(password):
        return {"username": u["username"], "role": u.get("role", "viewer")}
    return None


async def create_staff_user(username: str, password: str, role: str = "operator", actor: str = "admin"):
    uname = username.strip().lower()
    await staff_col.update_one({"username": uname}, {"$set": {"username": uname, "password_hash": hash_pin(password), "role": role, "updated_at": now_iso()}}, upsert=True)
    await log_staff_activity(actor, "ADD_STAFF", f"{uname} ({role})")


async def list_staff_users() -> list:
    res = []
    async for u in staff_col.find({}, {"password_hash": 0}):
        u.pop("_id", None)
        res.append(u)
    return res


async def delete_staff_user(username: str, actor: str = "admin") -> bool:
    if username == "admin":
        return False
    ok = (await staff_col.delete_one({"username": username})).deleted_count > 0
    if ok:
        await log_staff_activity(actor, "DEL_STAFF", username)
    return ok


async def create_magic_token(username: str = "admin", role: str = "superadmin", ttl_sec: int = 86400 * 7) -> str:
    tok = secrets.token_urlsafe(24)
    exp = time.time() + ttl_sec
    await tokens_col.insert_one({"_id": tok, "username": username, "role": role, "expires_at": exp})
    _TOKEN_CACHE[tok] = {"exp": min(exp, time.time() + 300), "user": {"username": username, "role": role}}
    return tok


async def verify_magic_token(tok: str):
    """5-min RAM token cache -> eliminates 1 MongoDB roundtrip on EVERY API click!"""
    if not tok:
        return None
    now = time.time()
    cached = _TOKEN_CACHE.get(tok)
    if cached and now < cached["exp"]:
        return cached["user"]
    doc = await tokens_col.find_one({"_id": tok})
    if not doc:
        _TOKEN_CACHE.pop(tok, None)
        return None
    if now > float(doc.get("expires_at", 0)):
        await tokens_col.delete_one({"_id": tok})
        _TOKEN_CACHE.pop(tok, None)
        return None
    user = {"username": doc["username"], "role": doc["role"]}
    _TOKEN_CACHE[tok] = {"exp": min(float(doc["expires_at"]), now + 300), "user": user}
    return user


async def get_full_dashboard_stats(server_slug: str = None, force: bool = False) -> dict:
    """
    Ultra-Fast Parallel Dashboard Stats:
    - 12s RAM cache (auto-invalidated on writes)
    - All MongoDB aggregations & counts execute in parallel via asyncio.gather (<80ms!)
    - Zero N+1 loops!
    """
    ckey = server_slug or "ALL"
    now = time.monotonic()
    hit = _DASH_CACHE.get(ckey)
    if not force and hit and (now - hit["ts"]) < 12.0:
        return hit["data"]

    match_q = {"server_slug": server_slug} if server_slug and server_slug != "ALL" else {}
    p1_pipeline = [
        {"$match": match_q},
        {"$group": {
            "_id": None,
            "total_courses": {"$sum": 1},
            "scanned_courses": {"$sum": {"$cond": [{"$eq": ["$is_scanned", True]}, 1, 0]}},
            "recorded_courses": {"$sum": {"$cond": [{"$eq": ["$batch_status", "recorded"]}, 1, 0]}},
            "locked_courses": {"$sum": {"$cond": [{"$eq": ["$locked_source", True]}, 1, 0]}},
            "part1_videos": {"$sum": {"$ifNull": ["$stats.videos", 0]}},
            "part1_pdfs": {"$sum": {"$ifNull": ["$stats.pdfs", 0]}},
            "total_sec": {"$sum": {"$ifNull": ["$stats.total_duration_sec", 0]}},
        }},
    ]
    p2_pipeline = [
        {"$match": match_q},
        {"$unwind": {"path": "$subjects", "preserveNullAndEmptyArrays": False}},
        {"$unwind": {"path": "$subjects.chapters", "preserveNullAndEmptyArrays": False}},
        {"$unwind": {"path": "$subjects.chapters.lessons", "preserveNullAndEmptyArrays": False}},
        {"$group": {
            "_id": None,
            "up_videos": {"$sum": {"$cond": [{"$ifNull": ["$subjects.chapters.lessons.video", False]}, 1, 0]}},
            "up_pdfs": {"$sum": {"$size": {"$ifNull": ["$subjects.chapters.lessons.pdfs", []]}}},
        }},
    ]

    async def _run_p1():
        agg = {"total_courses": 0, "scanned_courses": 0, "recorded_courses": 0, "locked_courses": 0, "part1_videos": 0, "part1_pdfs": 0, "total_sec": 0}
        for col in ([scanned_col, scanned_overflow_col] if scanned_overflow_col is not None else [scanned_col]):
            async for row in col.aggregate(p1_pipeline):
                for k in agg:
                    agg[k] += int(row.get(k) or 0)
        return agg

    async def _run_p2():
        uv = up = 0
        try:
            async for row in uploaded_col.aggregate(p2_pipeline):
                uv += int(row.get("up_videos") or 0)
                up += int(row.get("up_pdfs") or 0)
        except Exception:
            pass
        return uv, up

    (
        agg,
        (up_videos, up_pdfs),
        up_courses,
        servers_cnt,
        thumbs_cnt,
        recycle_cnt,
        failed_cnt,
        errors_cnt,
        storage,
        workers,
        active_job,
        gset,
    ) = await asyncio.gather(
        _run_p1(),
        _run_p2(),
        uploaded_col.count_documents(match_q),
        servers_col.estimated_document_count(),
        thumbs_col.estimated_document_count(),
        recycle_col.estimated_document_count(),
        failed_uploads_col.estimated_document_count(),
        errors_col.estimated_document_count(),
        get_mongo_storage_mb(),
        list_workers(),
        jobs_col.find_one({"status": "running"}),
        get_settings(),
    )

    data = {
        "servers_count": servers_cnt,
        "total_courses": agg["total_courses"],
        "scanned_courses": agg["scanned_courses"],
        "pending_scan_courses": max(0, agg["total_courses"] - agg["scanned_courses"]),
        "recorded_courses": agg["recorded_courses"],
        "live_courses": max(0, agg["total_courses"] - agg["recorded_courses"]),
        "locked_courses": agg["locked_courses"],
        "part1_videos": agg["part1_videos"],
        "part1_pdfs": agg["part1_pdfs"],
        "total_timing": format_duration_hm(agg["total_sec"]),
        "part2_courses": up_courses,
        "part2_videos": up_videos,
        "part2_pdfs": up_pdfs,
        "thumbs_cached": thumbs_cnt,
        "recycle_count": recycle_cnt,
        "failed_uploads": failed_cnt,
        "workers_total": len(workers),
        "workers_online": sum(1 for w in workers if w.get("online")),
        "dl_speed": ((active_job or {}).get("progress") or {}).get("dl_speed", "0 MB/s"),
        "up_speed": ((active_job or {}).get("progress") or {}).get("up_speed", "0 MB/s"),
        "errors_count": errors_cnt,
        "storage": storage,
        "today_uploaded_gb": round((gset.get("today_uploaded_bytes", 0)) / (1024 ** 3), 2),
        "last_daily_scan": gset.get("last_daily_scan"),
        "speed_mode": gset.get("speed_mode", "turbo"),
    }
    _DASH_CACHE[ckey] = {"ts": now, "data": data}
    return data


async def dump_dual_vault(server_slug: str = None) -> tuple:
    q = {"server_slug": server_slug} if server_slug and server_slug != "ALL" else {}
    p1, seen = [], set()
    for col in ([scanned_col, scanned_overflow_col] if scanned_overflow_col is not None else [scanned_col]):
        ids = [d["_id"] async for d in col.find(q, {"_id": 1})]
        for oid in ids:
            if oid in seen:
                continue
            seen.add(oid)
            doc = await col.find_one({"_id": oid})
            if doc:
                p1.append(doc)
    p2 = []
    p2_ids = [d["_id"] async for d in uploaded_col.find(q, {"_id": 1})]
    for oid in p2_ids:
        doc = await uploaded_col.find_one({"_id": oid})
        if doc:
            p2.append(doc)
    return p1, p2
