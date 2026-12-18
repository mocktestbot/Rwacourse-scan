import os
import json
import time
import asyncio
import psutil
from urllib.parse import quote as _url_quote
from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Form, Depends
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from db import (
    get_settings, update_setting, list_servers, get_server, upsert_server, delete_server,
    get_scanned_course, list_scanned_courses, get_all_uploaded_counts, update_course_meta,
    edit_mirror_node, add_mirror_node,
    soft_delete_course, list_recycle_bin, restore_from_recycle_bin, purge_recycle_bin,
    set_subject_topic_mapping, toggle_granular_skip, get_uploaded_lesson_map,
    set_course_channels, enqueue_termux_job, list_termux_jobs, update_job_control,
    list_failed_uploads, retry_all_failed_uploads,
    list_workers, send_worker_command, get_error_logs, clear_error_logs, get_recent_diffs,
    verify_staff_login, create_staff_user, list_staff_users, delete_staff_user,
    list_staff_activity, log_staff_activity,
    create_vip_key, verify_vip_key, list_vip_keys, revoke_vip_key,
    create_magic_token, verify_magic_token, get_full_dashboard_stats,
    import_legacy_mongo_data, deduplicate_and_recount,
    global_search_vault, get_latest_added_classes, get_uptime_strips, log_error,
)
from server_engine import (
    build_server_template_json, normalize_uploaded_server_json,
    test_server_connection, test_all_proxies, audit_course_links,
)
from exporters import (
    safe_filename, build_tree_and_flat_txt, build_m3u_playlist,
    build_offline_html, build_combo_txt, export_bulk_txt_zip,
    export_dual_vault_zip, restore_dual_vault_zip, import_txt_into_vault,
)
from scanner import (
    LIVE_CONSOLE, SCAN_STATE, sync_server_batch_list, run_batch_turbo_scan,
    run_daily_auto_scan_all, recheck_single_subject, recheck_single_chapter,
    recheck_single_lesson, heal_broken_links_in_course, retest_locked_courses, console_log,
)

app = FastAPI(title="RWA Hybrid Pro v5.1 Zero-Lag Control Center")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.add_middleware(GZipMiddleware, minimum_size=500)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
BOT_NOTIFY_FN = None

# Prime non-blocking CPU counter once
psutil.cpu_percent(interval=None)


@app.exception_handler(Exception)
async def global_crash_shield(request: Request, exc: Exception):
    await log_error("WEB", f"Unhandled web exception on {request.url.path}: {exc}")
    return JSONResponse(status_code=500, content={"ok": False, "detail": str(exc)})


async def require_auth(request: Request):
    tok = request.headers.get("X-Auth-Token") or request.query_params.get("token")
    if not tok:
        raise HTTPException(status_code=401, detail="Login required")
    user = await verify_magic_token(tok)
    if not user:
        raise HTTPException(status_code=401, detail="Session expired")
    return user


async def require_superadmin(user=Depends(require_auth)):
    if user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin permission required")
    return user


@app.get("/health")
async def health():
    return {"ok": True, "status": "alive", "v": "5.1", "ts": int(time.time())}


@app.get("/", response_class=HTMLResponse)
async def index_page():
    with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-cache"})


@app.post("/api/auth/login")
async def api_login(payload: dict):
    user = await verify_staff_login(payload.get("username", "admin"), payload.get("password", ""))
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username or PIN")
    token = await create_magic_token(user["username"], user["role"], ttl_sec=86400 * 7)
    return {"ok": True, "token": token, "user": user}


@app.get("/api/auth/verify")
async def api_verify(user=Depends(require_auth)):
    return {"ok": True, "user": user}


# ================= DASHBOARD (PARALLEL & ZERO-LAG) =================
@app.get("/api/dashboard")
async def api_dashboard(server_slug: str = "ALL", force: bool = False, user=Depends(require_auth)):
    t0 = time.monotonic()
    stats, diffs = await asyncio.gather(
        get_full_dashboard_stats(server_slug, force=force),
        get_recent_diffs(10),
    )
    ping_ms = int((time.monotonic() - t0) * 1000)
    mem = psutil.virtual_memory()
    return {
        "ok": True, "ping_ms": ping_ms,
        "render": {"cpu_pct": psutil.cpu_percent(interval=None), "ram_pct": mem.percent},
        "stats": stats, "scan_state": SCAN_STATE,
        "console": list(LIVE_CONSOLE)[-45:], "recent_diffs": diffs,
    }


@app.get("/api/search")
async def api_global_search(q: str = "", server_slug: str = "ALL", user=Depends(require_auth)):
    return {"ok": True, "results": await global_search_vault(q, server_slug, limit=40, public_only=False)}


@app.get("/api/uptime")
async def api_uptime(user=Depends(require_auth)):
    return {"ok": True, **(await get_uptime_strips())}


@app.post("/api/vault/import-legacy")
async def api_import_legacy(payload: dict = None, user=Depends(require_auth)):
    slug = (payload or {}).get("server_slug", "rwa_main")
    res = await import_legacy_mongo_data(slug)
    console_log(f"📥 Legacy Import: P1={res['imported_part1']}, P2={res['imported_part2']} ({res['scanned_dbs']})")
    return {"ok": True, "result": res}


@app.post("/api/courses/deduplicate")
async def api_dedup(payload: dict = None, user=Depends(require_auth)):
    slug = (payload or {}).get("server_slug", "rwa_main")
    res = await deduplicate_and_recount(slug)
    await log_staff_activity(user["username"], "DEDUPLICATE_RECOUNT", str(res))
    return {"ok": True, "result": res}


@app.post("/api/courses/scan-control")
async def api_scan_ctrl(payload: dict, user=Depends(require_auth)):
    act = payload.get("action")
    if act == "pause":
        SCAN_STATE["paused"] = True
    elif act == "resume":
        SCAN_STATE["paused"] = False
    elif act == "skip_current":
        SCAN_STATE["skip_current"] = True
    elif act == "stop":
        SCAN_STATE["stop_requested"] = True
        SCAN_STATE["paused"] = False
    elif act == "set_speed_mode":
        mode = payload.get("speed_mode", "turbo")
        if mode in ("turbo", "fast", "safe"):
            await update_setting("speed_mode", mode)
            SCAN_STATE["speed_mode"] = mode
    return {"ok": True, "scan_state": SCAN_STATE}


@app.post("/api/courses/stop-scan")
async def api_stop_scan(user=Depends(require_auth)):
    SCAN_STATE["stop_requested"] = True
    SCAN_STATE["paused"] = False
    return {"ok": True}


# ================= MULTI-SERVER MANAGER =================
@app.get("/api/servers")
async def api_servers(user=Depends(require_auth)):
    return {"ok": True, "servers": await list_servers()}


@app.get("/api/servers/template")
async def api_server_tpl():
    return JSONResponse(content=build_server_template_json(), headers={"Content-Disposition": 'attachment; filename="server_config_template.json"'})


@app.post("/api/servers")
async def api_save_server(payload: dict, user=Depends(require_superadmin)):
    try:
        saved = await upsert_server(normalize_uploaded_server_json(payload))
        await log_staff_activity(user["username"], "SAVE_SERVER", saved["slug"])
        return {"ok": True, "server": saved}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/servers/upload-json")
async def api_upload_srv_json(file: UploadFile = File(...), user=Depends(require_superadmin)):
    try:
        data = json.loads((await file.read()).decode("utf-8"))
        saved = [await upsert_server(normalize_uploaded_server_json(x)) for x in (data if isinstance(data, list) else [data])]
        return {"ok": True, "count": len(saved), "servers": saved}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")


@app.delete("/api/servers/{slug}")
async def api_del_server(slug: str, user=Depends(require_superadmin)):
    await log_staff_activity(user["username"], "DELETE_SERVER", slug)
    return {"ok": await delete_server(slug)}


@app.post("/api/servers/{slug}/test")
async def api_test_srv(slug: str, user=Depends(require_auth)):
    srv = await get_server(slug)
    if not srv:
        raise HTTPException(status_code=404, detail="Server not found")
    return {"ok": True, "result": await test_server_connection(srv)}


@app.post("/api/servers/{slug}/sync")
async def api_sync_srv(slug: str, user=Depends(require_auth)):
    return {"ok": True, "result": await sync_server_batch_list(slug)}


@app.post("/api/proxies/test")
async def api_test_proxies(user=Depends(require_auth)):
    return {"ok": True, "proxies": await test_all_proxies()}


# ================= COURSES (100x FASTER: 2 PARALLEL QUERIES TOTAL, ZERO N+1!) =================
@app.get("/api/courses")
async def api_courses(server_slug: str = "rwa_main", only_scanned: bool = False, user=Depends(require_auth)):
    docs, up_counts = await asyncio.gather(
        list_scanned_courses(server_slug, only_scanned=only_scanned),
        get_all_uploaded_counts(server_slug),
    )
    for d in docs:
        d["uploaded_classes"] = up_counts.get(d["_id"], 0)
    return {"ok": True, "courses": docs}


@app.post("/api/courses/retest-locked")
async def api_retest_locked(payload: dict, user=Depends(require_auth)):
    return {"ok": True, "result": await retest_locked_courses(payload.get("server_slug", "rwa_main"))}


@app.post("/api/courses/bulk-action")
async def api_courses_bulk(payload: dict, user=Depends(require_auth)):
    action = payload.get("action")
    slug = payload.get("server_slug", "rwa_main")
    cids = [str(x) for x in (payload.get("course_ids") or [])]
    if not cids:
        raise HTTPException(status_code=400, detail="Select at least 1 course")

    if action in ("force_scan", "delta_update"):
        if SCAN_STATE["running"]:
            raise HTTPException(status_code=409, detail="Scan already running")
        is_delta = (action == "delta_update")
        asyncio.create_task(run_batch_turbo_scan(
            slug, cids, delta_only=is_delta,
            force_refresh_links=bool(payload.get("force_refresh", False)),
            mode="delta" if is_delta else "turbo", time_limit_min=0, bot_notify_cb=BOT_NOTIFY_FN,
        ))
        return {"ok": True, "message": f"{'🆕 New Update (Delta)' if is_delta else '🚀 Turbo Scan'} started ({len(cids)} courses)"}

    if action in ("mode_daily", "mode_one_time", "mode_off"):
        mode_val = action.replace("mode_", "")
        await asyncio.gather(*(update_course_meta(slug, cid, {"scan_mode": mode_val}) for cid in cids))
        return {"ok": True, "message": f"Updated {len(cids)} courses to '{mode_val.upper()}'"}

    if action == "mark_recorded":
        await asyncio.gather(*(update_course_meta(slug, cid, {"batch_status": "recorded", "scan_mode": "off"}) for cid in cids))
        return {"ok": True, "message": "Marked as Recorded"}

    if action == "mark_live":
        await asyncio.gather(*(update_course_meta(slug, cid, {"batch_status": "live"}) for cid in cids))
        return {"ok": True, "message": "Marked as Live"}

    if action in ("set_free", "set_vip"):
        tier = "vip" if action == "set_vip" else "free"
        await asyncio.gather(*(update_course_meta(slug, cid, {"access_tier": tier}) for cid in cids))
        return {"ok": True, "message": f"Access tier set to {tier.upper()}"}

    if action == "set_priority":
        p = int(payload.get("priority", 3))
        await asyncio.gather(*(update_course_meta(slug, cid, {"priority": p}) for cid in cids))
        return {"ok": True, "message": "Priority updated"}

    if action == "queue_termux":
        q, cf = payload.get("quality", "best"), payload.get("content_filter", "both")
        jids = []
        for cid in cids:
            doc = await get_scanned_course(slug, cid)
            if doc and doc.get("is_scanned"):
                jids.append(await enqueue_termux_job(slug, cid, doc["title"], "upload_course", q, cf))
        return {"ok": True, "message": f"Queued {len(jids)} courses for Termux ({q})", "job_ids": jids}

    raise HTTPException(status_code=400, detail="Unknown action")


@app.post("/api/courses/bulk-txt-zip")
async def api_bulk_txt(payload: dict, user=Depends(require_auth)):
    slug = payload.get("server_slug", "rwa_main")
    cids = [str(x) for x in (payload.get("course_ids") or [])]
    zpath = await export_bulk_txt_zip([(slug, cid) for cid in cids], fmt=payload.get("format", "tree"), link_mode=payload.get("link_mode", "original"))
    return FileResponse(zpath, filename=os.path.basename(zpath))


# ================= COURSE MIRROR (PARALLEL LOAD + GZIP) =================
@app.get("/api/mirror/{server_slug}/{course_id}")
async def api_mirror(server_slug: str, course_id: str, user=Depends(require_auth)):
    doc, up_map, srv, st = await asyncio.gather(
        get_scanned_course(server_slug, course_id),
        get_uploaded_lesson_map(server_slug, course_id),
        get_server(server_slug),
        get_settings(),
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Course not found")
    srv = srv or {}
    workers = st.get("cf_worker_urls") or []
    hls_proxy = f"{srv.get('base_url', '').rstrip('/')}/hls.php" if srv.get("adapter_type", "rwa_php") == "rwa_php" else ""
    return {
        "ok": True, "course": doc, "uploaded_map": up_map,
        "cf_proxy": workers[0] if (st.get("use_cf_worker") and workers) else "",
        "hls_proxy": hls_proxy,
    }


@app.post("/api/mirror/{server_slug}/{course_id}/edit/{level}")
async def api_mirror_edit(server_slug: str, course_id: str, level: str, payload: dict, user=Depends(require_auth)):
    return {"ok": True, "stats": await edit_mirror_node(server_slug, course_id, level, payload, actor=user["username"])}


@app.post("/api/mirror/{server_slug}/{course_id}/add/{level}")
async def api_mirror_add(server_slug: str, course_id: str, level: str, payload: dict, user=Depends(require_auth)):
    return {"ok": True, "stats": await add_mirror_node(server_slug, course_id, level, payload, actor=user["username"])}


@app.post("/api/mirror/{server_slug}/{course_id}/delete")
async def api_mirror_delete_course(server_slug: str, course_id: str, payload: dict = None, user=Depends(require_auth)):
    ok = await soft_delete_course(server_slug, course_id, also_delete_part2=bool((payload or {}).get("also_delete_part2", False)), actor=user["username"])
    return {"ok": ok, "message": "Course moved to 7-day Recycle Bin"}


@app.get("/api/recycle-bin")
async def api_get_bin(user=Depends(require_auth)):
    return {"ok": True, "items": await list_recycle_bin()}


@app.post("/api/recycle-bin/restore")
async def api_restore_bin(payload: dict, user=Depends(require_auth)):
    return {"ok": await restore_from_recycle_bin(payload["key"], actor=user["username"])}


@app.post("/api/recycle-bin/purge")
async def api_purge_bin(payload: dict = None, user=Depends(require_superadmin)):
    return {"ok": True, "purged": await purge_recycle_bin((payload or {}).get("key"), actor=user["username"])}


@app.post("/api/mirror/{server_slug}/{course_id}/recheck")
async def api_mirror_recheck(server_slug: str, course_id: str, payload: dict, user=Depends(require_auth)):
    level = payload.get("level")
    if level == "subject":
        return {"ok": True, "result": await recheck_single_subject(server_slug, course_id, str(payload["subject_id"]), bool(payload.get("force_refresh", True)))}
    if level == "chapter":
        return {"ok": True, "result": await recheck_single_chapter(server_slug, course_id, str(payload["subject_id"]), str(payload["chapter_id"]), bool(payload.get("force_refresh", True)))}
    if level == "lesson":
        res = await recheck_single_lesson(server_slug, course_id, str(payload["subject_id"]), str(payload["chapter_id"]), str(payload["lesson_id"]))
        return {"ok": res.get("ok", False), "result": res}
    raise HTTPException(status_code=400, detail="Unknown recheck level")


@app.post("/api/mirror/{server_slug}/{course_id}/heal")
async def api_mirror_heal(server_slug: str, course_id: str, user=Depends(require_auth)):
    return {"ok": True, "result": await heal_broken_links_in_course(server_slug, course_id)}


@app.post("/api/mirror/{server_slug}/{course_id}/skip")
async def api_skip(server_slug: str, course_id: str, payload: dict, user=Depends(require_auth)):
    return {"ok": True, "skips": await toggle_granular_skip(server_slug, course_id, payload.get("scope", ""), payload.get("item_id"))}


@app.post("/api/mirror/{server_slug}/{course_id}/subject-topic")
async def api_sub_topic(server_slug: str, course_id: str, payload: dict, user=Depends(require_auth)):
    return {"ok": True, "subject_topics": await set_subject_topic_mapping(server_slug, course_id, str(payload.get("subject_id")), payload.get("topic_thread_id"))}


@app.post("/api/mirror/{server_slug}/{course_id}/rules")
async def api_rules(server_slug: str, course_id: str, payload: dict, user=Depends(require_auth)):
    allowed = ("priority", "scan_mode", "daily_scan", "watchlist", "batch_status", "category", "pinned", "access_tier", "locked_source", "custom_rules")
    updates = {k: payload[k] for k in allowed if k in payload}
    await update_course_meta(server_slug, course_id, updates)
    rules = payload.get("custom_rules") or {}
    if rules.get("media_channel_id") and rules.get("thumb_channel_id"):
        doc = await get_scanned_course(server_slug, course_id)
        await set_course_channels(server_slug, course_id, (doc or {}).get("title", course_id), int(rules["media_channel_id"]), int(rules["thumb_channel_id"]))
    await log_staff_activity(user["username"], "UPDATE_COURSE_RULES", f"{server_slug}::{course_id}")
    return {"ok": True}


@app.get("/api/export/{server_slug}/{course_id}/{fmt}")
async def api_export(server_slug: str, course_id: str, fmt: str, link_mode: str = "original", user=Depends(require_auth)):
    doc = await get_scanned_course(server_slug, course_id)
    if not doc or not doc.get("tree"):
        raise HTTPException(status_code=404, detail="Course not scanned yet")
    srv = await get_server(server_slug) or {}
    fname = f"{server_slug}_{safe_filename(doc['title'])}_{course_id}"
    hbase = srv.get("base_url") or "https://rwa.studybeepro.site"
    if fmt in ("tree", "flat"):
        t_tr, t_fl = build_tree_and_flat_txt(doc["tree"], srv.get("name", server_slug), doc.get("batch_status", "live"), link_mode, hbase)
        return PlainTextResponse(t_fl if fmt == "flat" else t_tr, headers={"Content-Disposition": f'attachment; filename="{fname}_{fmt}_{link_mode}.txt"'})
    if fmt == "m3u":
        return PlainTextResponse(build_m3u_playlist(doc["tree"], link_mode, hbase), headers={"Content-Disposition": f'attachment; filename="{fname}.m3u"'})
    if fmt == "html":
        return HTMLResponse(build_offline_html(doc["tree"], srv.get("name", server_slug)), headers={"Content-Disposition": f'attachment; filename="{fname}.html"'})
    if fmt == "json":
        return JSONResponse(doc["tree"], headers={"Content-Disposition": f'attachment; filename="{fname}.json"'})
    raise HTTPException(status_code=400, detail="Unknown format")


@app.post("/api/audit/{server_slug}/{course_id}")
async def api_audit(server_slug: str, course_id: str, user=Depends(require_auth)):
    doc = await get_scanned_course(server_slug, course_id)
    if not doc or not doc.get("tree"):
        raise HTTPException(status_code=404, detail="Course not scanned")
    return {"ok": True, "audit": await audit_course_links(server_slug, doc["tree"])}


# ================= DIRECT .TXT IMPORTER, VAULT RESTORE, VIP KEYS & TERMUX =================
@app.post("/api/txt/import")
async def api_txt_import(file: UploadFile = File(...), title: str = Form(""), server_slug: str = Form("custom_txt"), user=Depends(require_auth)):
    raw = (await file.read()).decode("utf-8", errors="ignore")
    cname = title.strip() or os.path.splitext(file.filename or "Imported_Course")[0]
    res = await import_txt_into_vault(raw, cname, server_slug=server_slug.strip() or "custom_txt")
    await log_staff_activity(user["username"], "IMPORT_TXT", f"{res['title']} ({res['course_id']})")
    return {"ok": True, "result": res}


@app.post("/api/vault/restore-zip")
async def api_restore_zip(file: UploadFile = File(...), user=Depends(require_superadmin)):
    res = await restore_dual_vault_zip(await file.read())
    await log_staff_activity(user["username"], "RESTORE_BACKUP_ZIP", str(res))
    return {"ok": True, "result": res}


@app.get("/api/vip-keys")
async def api_vip_list(user=Depends(require_auth)):
    return {"ok": True, "keys": await list_vip_keys()}


@app.post("/api/vip-keys")
async def api_vip_create(payload: dict, user=Depends(require_auth)):
    k = await create_vip_key(int(payload.get("days", 30)), payload.get("note", ""), user["username"])
    k.pop("_id", None)
    return {"ok": True, "key": k}


@app.delete("/api/vip-keys/{code}")
async def api_vip_del(code: str, user=Depends(require_auth)):
    return {"ok": await revoke_vip_key(code, user["username"])}


@app.post("/api/daily/run")
async def api_daily_run(user=Depends(require_auth)):
    if SCAN_STATE["running"]:
        raise HTTPException(status_code=409, detail="Scan already running")
    asyncio.create_task(run_daily_auto_scan_all(BOT_NOTIFY_FN))
    return {"ok": True, "message": "Smart Delta Daily Scan started!"}


@app.get("/api/termux/overview")
async def api_termux(user=Depends(require_auth)):
    workers, jobs, failed = await asyncio.gather(list_workers(), list_termux_jobs(35), list_failed_uploads(50))
    return {"ok": True, "workers": workers, "jobs": jobs, "failed": failed}


@app.post("/api/termux/failed/retry")
async def api_retry_failed(user=Depends(require_auth)):
    return {"ok": True, "retried_count": await retry_all_failed_uploads()}


@app.post("/api/termux/job/{job_id}/control")
async def api_job_ctrl(job_id: str, payload: dict, user=Depends(require_auth)):
    for k in ("pause", "skip", "cancel", "quality_override"):
        if k in payload:
            await update_job_control(job_id, k, payload[k])
    return {"ok": True}


@app.post("/api/termux/worker/{worker_id}/command")
async def api_worker_cmd(worker_id: str, payload: dict, user=Depends(require_auth)):
    await send_worker_command(worker_id, payload.get("cmd", ""), payload.get("payload") or {})
    return {"ok": True}


@app.get("/api/settings")
async def api_get_set(user=Depends(require_auth)):
    st = await get_settings()
    st.pop("_id", None)
    return {"ok": True, "settings": st}


@app.post("/api/settings")
async def api_upd_set(payload: dict, user=Depends(require_superadmin)):
    for k, v in payload.items():
        if k != "_id":
            await update_setting(k, v)
    await log_staff_activity(user["username"], "UPDATE_SETTINGS", ", ".join(list(payload.keys())[:5]))
    return {"ok": True}


@app.get("/api/vault/export-zip")
async def api_vault_zip(server_slug: str = "ALL", user=Depends(require_auth)):
    zp = await export_dual_vault_zip(None if server_slug == "ALL" else server_slug)
    return FileResponse(zp, filename=os.path.basename(zp))


@app.post("/api/combos/download")
async def api_combo_dl(payload: dict, user=Depends(require_auth)):
    txt = await build_combo_txt(payload.get("name", "Combo"), payload.get("items") or [], payload.get("link_mode", "original"))
    return PlainTextResponse(txt, headers={"Content-Disposition": 'attachment; filename="custom_combo.txt"'})


@app.get("/api/staff")
async def api_staff_list(user=Depends(require_superadmin)):
    staff, activity = await asyncio.gather(list_staff_users(), list_staff_activity(40))
    return {"ok": True, "staff": staff, "activity": activity}


@app.post("/api/staff")
async def api_staff_add(payload: dict, user=Depends(require_superadmin)):
    await create_staff_user(payload["username"], payload["password"], payload.get("role", "operator"), user["username"])
    return {"ok": True}


@app.delete("/api/staff/{username}")
async def api_staff_del(username: str, user=Depends(require_superadmin)):
    return {"ok": await delete_staff_user(username, user["username"])}


@app.get("/api/errors")
async def api_errors(source: str = "ALL", limit: int = 80, user=Depends(require_auth)):
    return {"ok": True, "errors": await get_error_logs(source, limit)}


@app.delete("/api/errors")
async def api_clear_errs(user=Depends(require_superadmin)):
    await clear_error_logs()
    return {"ok": True}


# ==============================================================================
# MINI WEBSITE AUTO-SYNC BRIDGE API
# ==============================================================================
async def _check_mini_guard(request: Request):
    st = await get_settings()
    secret = (st.get("mini_api_secret") or "").strip()
    if secret:
        got = request.headers.get("X-Mini-Secret") or request.query_params.get("secret") or ""
        if got != secret:
            raise HTTPException(status_code=403, detail="Invalid Mini Website API secret")
    allowed = [o.strip().rstrip("/").lower() for o in (st.get("mini_allowed_origins") or []) if o.strip()]
    if allowed:
        origin = (request.headers.get("origin") or request.headers.get("referer") or "").rstrip("/").lower()
        if origin and not any(origin.startswith(a) for a in allowed):
            raise HTTPException(status_code=403, detail="Origin not allowed")
    return st


def _build_mini_play_url(raw_url: str, srv: dict, cf_proxy: str) -> str:
    if not raw_url:
        return ""
    base_url = (srv.get("base_url") or "").rstrip("/")
    if "rojgarwithankit.co.in" in raw_url and base_url:
        return f"{base_url}/hls.php?url={_url_quote(raw_url, safe='')}"
    if cf_proxy and ".m3u8" in raw_url.lower():
        return f"{cf_proxy.rstrip('/')}/?url={_url_quote(raw_url, safe='')}"
    return raw_url


@app.get("/api/mini/version")
async def mini_version(request: Request):
    st = await _check_mini_guard(request)
    return {
        "ok": True, "version": int(st.get("mini_version_ts") or 1),
        "notice_enabled": bool(st.get("mini_notice_enabled")), "notice_text": st.get("mini_notice_text") or "",
        "maintenance_mode": bool(st.get("mini_maintenance_mode")), "maintenance_msg": st.get("mini_maintenance_msg") or "Maintenance in progress...",
    }


@app.post("/api/mini/verify-key")
async def mini_verify_vip(request: Request, payload: dict):
    await _check_mini_guard(request)
    return {"ok": await verify_vip_key(payload.get("key", ""))}


@app.get("/api/mini/latest")
async def mini_latest_classes(request: Request):
    await _check_mini_guard(request)
    return {"ok": True, "items": await get_latest_added_classes(25)}


@app.get("/api/mini/search")
async def mini_search(request: Request, q: str = ""):
    await _check_mini_guard(request)
    return {"ok": True, "results": await global_search_vault(q, "ALL", limit=25, public_only=True)}


@app.get("/api/mini/courses")
async def mini_list_courses(request: Request, server: str = "ALL", q: str = ""):
    st = await _check_mini_guard(request)
    if st.get("mini_maintenance_mode"):
        return {"ok": True, "maintenance": True, "maintenance_msg": st.get("mini_maintenance_msg", ""), "courses": [], "servers": []}

    docs, srvs = await asyncio.gather(
        list_scanned_courses(None if server == "ALL" else server, only_scanned=True),
        list_servers(),
    )
    srv_map = {s["slug"]: s.get("name", s["slug"]) for s in srvs}
    query = q.strip().lower()
    courses = []
    for d in docs:
        if (d.get("skips") or {}).get("course"):
            continue
        cst = d.get("stats") or {}
        if (cst.get("subjects", 0) + cst.get("videos", 0) + cst.get("pdfs", 0)) == 0:
            continue
        title = d.get("title") or f"Batch {d.get('course_id')}"
        if query and query not in title.lower() and query != str(d.get("course_id")):
            continue
        slug = d.get("server_slug", "rwa_main")
        courses.append({
            "key": f"{slug}::{d['course_id']}", "server_slug": slug, "server_name": srv_map.get(slug, slug),
            "course_id": str(d["course_id"]), "title": title, "thumbnail": d.get("thumbnail") or "",
            "status": d.get("batch_status", "live"), "category": d.get("category", "General"),
            "pinned": bool(d.get("pinned", False)), "access_tier": d.get("access_tier", "free"),
            "stats": cst, "updated_at": d.get("updated_at") or "",
        })
    return {
        "ok": True, "version": int(st.get("mini_version_ts") or 1),
        "notice_enabled": bool(st.get("mini_notice_enabled")), "notice_text": st.get("mini_notice_text") or "",
        "total": len(courses), "servers": [{"slug": k, "name": v} for k, v in srv_map.items()], "courses": courses,
    }


@app.get("/api/mini/course/{server_slug}/{course_id}")
async def mini_course_tree(request: Request, server_slug: str, course_id: str, vip_key: str = ""):
    st = await _check_mini_guard(request)
    if st.get("mini_maintenance_mode"):
        raise HTTPException(status_code=503, detail=st.get("mini_maintenance_msg", "Maintenance"))

    doc, srv = await asyncio.gather(get_scanned_course(server_slug, course_id), get_server(server_slug))
    if not doc or not doc.get("tree") or (doc.get("skips") or {}).get("course"):
        raise HTTPException(status_code=404, detail="Course not available")

    if doc.get("access_tier") == "vip":
        supplied = vip_key or request.headers.get("X-Vip-Key") or ""
        if not await verify_vip_key(supplied):
            raise HTTPException(status_code=402, detail="VIP_LOCKED")

    skips = doc.get("skips") or {}
    skip_subs = set(str(x) for x in skips.get("subjects", []))
    skip_chaps = set(str(x) for x in skips.get("chapters", []))
    skip_les = set(str(x) for x in skips.get("lessons", []))
    skip_vids = set(str(x) for x in skips.get("videos", []))
    skip_pdfs = set(str(x) for x in skips.get("pdfs", []))

    srv = srv or {}
    workers = st.get("cf_worker_urls") or []
    cf_proxy = workers[0] if (st.get("use_cf_worker") and workers) else ""

    clean_subjects = []
    for s in (doc["tree"].get("subjects") or []):
        sid = str(s.get("id", ""))
        if sid in skip_subs:
            continue
        clean_chaps, sub_vids, sub_pdfs = [], 0, 0
        for c in (s.get("chapters") or []):
            chid = str(c.get("id", ""))
            if chid in skip_chaps:
                continue
            clean_lessons = []
            for l in (c.get("lessons") or []):
                lid = str(l.get("id", ""))
                if lid in skip_les:
                    continue
                raw_v = "" if lid in skip_vids else (l.get("video_url") or "")
                pdfs = [] if lid in skip_pdfs else (l.get("pdfs") or [])
                if raw_v:
                    sub_vids += 1
                sub_pdfs += len(pdfs)
                clean_lessons.append({
                    "id": lid, "title": l.get("title") or "", "thumbnail": l.get("thumbnail") or "",
                    "video_url": raw_v, "play_url": _build_mini_play_url(raw_v, srv, cf_proxy),
                    "pdfs": pdfs, "duration": int(l.get("duration") or 0),
                })
            clean_chaps.append({"id": chid, "title": c.get("title") or "", "lessons": clean_lessons})
        clean_subjects.append({
            "id": sid, "title": s.get("title") or "", "thumbnail": s.get("thumbnail") or "",
            "video_count": sub_vids, "pdf_count": sub_pdfs, "chapters": clean_chaps,
        })

    return {
        "ok": True,
        "course": {
            "server_slug": server_slug, "server_name": srv.get("name", server_slug),
            "course_id": str(course_id), "title": doc.get("title") or "",
            "thumbnail": doc.get("thumbnail") or "", "status": doc.get("batch_status", "live"),
            "category": doc.get("category", "General"), "access_tier": doc.get("access_tier", "free"),
            "stats": doc.get("stats") or {}, "updated_at": doc.get("updated_at") or "",
            "subjects": clean_subjects,
        },
    }
