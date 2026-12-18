import json
import time
import random
import asyncio
import aiohttp
from urllib.parse import urlencode
from config import (
    SPEED_PROFILES,
    RETRY_BACKOFF,
    NET_SLEEP_CHECK_SEC,
    CIRCUIT_BREAKER_THRESHOLD,
    CIRCUIT_BREAKER_COOLDOWN_SEC,
    PROXY_COOLDOWN_SEC,
)
from db import (
    get_settings,
    update_setting,
    get_server,
    log_error,
    record_uptime_ping,
    normalize_proxy_url,
    DEFAULT_RWA_SERVER,
)

_HTTP_SESSION = None
_PROXY_STATS = {}  # {url: {"avg_ms": 150, "cooldown_until": 0.0}}
_CONSECUTIVE_BLOCKS = 0
_CIRCUIT_OPEN_UNTIL = 0.0
_SETTINGS_CACHE = {"ts": 0.0, "data": None}

_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; SM-E135F) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
]


async def get_shared_session() -> aiohttp.ClientSession:
    global _HTTP_SESSION
    if _HTTP_SESSION is None or _HTTP_SESSION.closed:
        connector = aiohttp.TCPConnector(limit=40, limit_per_host=20, ttl_dns_cache=300, enable_cleanup_closed=True)
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        _HTTP_SESSION = aiohttp.ClientSession(connector=connector, timeout=timeout)
    return _HTTP_SESSION


async def close_shared_session():
    global _HTTP_SESSION
    if _HTTP_SESSION and not _HTTP_SESSION.closed:
        await _HTTP_SESSION.close()
        _HTTP_SESSION = None


async def get_cached_settings() -> dict:
    now = time.monotonic()
    if _SETTINGS_CACHE["data"] is None or (now - _SETTINGS_CACHE["ts"]) > 8.0:
        _SETTINGS_CACHE["data"] = await get_settings()
        _SETTINGS_CACHE["ts"] = now
    return _SETTINGS_CACHE["data"]


async def wait_for_network_recovery(status_cb=None, stop_check=None) -> bool:
    sess = await get_shared_session()
    while True:
        if stop_check and stop_check():
            return False
        try:
            async with sess.get("https://1.1.1.1", timeout=8) as r:
                if r.status < 500:
                    if status_cb:
                        await status_cb("🌐 Network restored! Auto-resuming...")
                    return True
        except Exception:
            pass
        if status_cb:
            await status_cb(f"😴 Network Sleep ({NET_SLEEP_CHECK_SEC}s baad recheck)...")
        await asyncio.sleep(NET_SLEEP_CHECK_SEC)


def extract_json_path(obj, path: str, default=None):
    if obj is None:
        return default
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return default
    return cur


def build_server_template_json() -> dict:
    tpl = dict(DEFAULT_RWA_SERVER)
    tpl["slug"] = "my_custom_server"
    tpl["name"] = "My Custom Coaching Server"
    tpl["_instructions"] = (
        "Fill server details & upload in Admin Panel -> Multi-Server Manager. "
        "backup_tokens accepts a list of {'headers': {...}, 'cookies': {...}} for auto token rotation."
    )
    return tpl


def normalize_uploaded_server_json(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Uploaded file must be a JSON object")
    name = (raw.get("name") or "").strip()
    slug = (raw.get("slug") or name).strip().lower().replace(" ", "_")
    base_url = (raw.get("base_url") or "").strip().rstrip("/")
    if not slug or not base_url:
        raise ValueError("'name'/'slug' aur 'base_url' mandatory hain.")
    cleaned = dict(raw)
    cleaned.pop("_instructions", None)
    cleaned["slug"] = slug
    cleaned["name"] = name or slug
    cleaned["base_url"] = base_url
    cleaned.setdefault("adapter_type", "rwa_php")
    cleaned.setdefault("enabled", True)
    cleaned.setdefault("headers", {})
    cleaned.setdefault("cookies", {})
    cleaned.setdefault("backup_tokens", [])
    cleaned.setdefault("extra_params", {})
    cleaned.setdefault("additional_links", {})
    cleaned.setdefault("endpoints", dict(DEFAULT_RWA_SERVER["endpoints"]))
    cleaned.setdefault("response_paths", dict(DEFAULT_RWA_SERVER["response_paths"]))
    if cleaned.get("proxy_override"):
        cleaned["proxy_override"] = normalize_proxy_url(cleaned["proxy_override"])
    return cleaned


def _format_endpoint(server: dict, ep_key: str, **kwargs) -> str:
    eps = server.get("endpoints") or {}
    tpl = eps.get(ep_key) or DEFAULT_RWA_SERVER["endpoints"].get(ep_key, "")
    vals = {
        "base_url": (server.get("base_url") or "").rstrip("/"),
        "course_id": kwargs.get("course_id", ""),
        "subject_id": kwargs.get("subject_id", ""),
        "chapter_id": kwargs.get("chapter_id", ""),
        "lesson_id": kwargs.get("lesson_id", ""),
        "cursor": kwargs.get("cursor", ""),
    }
    url = tpl.format(**vals)
    extra = dict(server.get("extra_params") or {})
    if kwargs.get("cursor") and "{cursor}" not in tpl:
        extra["cursor"] = kwargs["cursor"]
    if extra:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urlencode(extra)}"
    return url


def _build_token_variants(server: dict) -> list:
    """Primary headers/cookies + any backup_tokens configured on the server."""
    variants = [{"headers": server.get("headers") or {}, "cookies": server.get("cookies") or {}}]
    for bt in (server.get("backup_tokens") or []):
        if isinstance(bt, dict) and (bt.get("headers") or bt.get("cookies")):
            merged_h = dict(server.get("headers") or {})
            merged_h.update(bt.get("headers") or {})
            variants.append({"headers": merged_h, "cookies": bt.get("cookies") or server.get("cookies") or {}})
    return variants


def _compose_headers(variant: dict) -> dict:
    h = dict(variant.get("headers") or {})
    h.setdefault("User-Agent", random.choice(_UA_POOL))
    h.setdefault("Accept", "*/*")
    h.setdefault("Accept-Language", "en-IN,en-US;q=0.9,en;q=0.8")
    h.setdefault("Sec-Fetch-Mode", "cors")
    h.setdefault("Sec-Fetch-Site", "cross-site")
    h.setdefault("Sec-Fetch-Dest", "empty")
    cookies = variant.get("cookies") or {}
    if isinstance(cookies, dict) and cookies:
        h["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    elif isinstance(cookies, str) and cookies.strip():
        h["Cookie"] = cookies.strip()
    return h


def _pick_fastest_proxy(server: dict, st: dict):
    override = normalize_proxy_url(server.get("proxy_override") or "")
    if override:
        return override
    if not st.get("use_cf_worker"):
        return None
    disabled = set(normalize_proxy_url(x) for x in (st.get("disabled_workers") or []))
    pool = [normalize_proxy_url(u) for u in (st.get("cf_worker_urls") or []) if str(u).strip()]
    now = time.time()
    healthy = [u for u in pool if u and u not in disabled and _PROXY_STATS.get(u, {}).get("cooldown_until", 0) <= now]
    if not healthy:
        healthy = [u for u in pool if u and u not in disabled]
    if not healthy:
        return None
    # Weighted pick favoring lowest avg_ms (with small jitter to distribute load)
    healthy.sort(key=lambda u: _PROXY_STATS.get(u, {}).get("avg_ms", 200) + random.randint(0, 60))
    return healthy[0]


def _update_proxy_metrics(proxy_url: str, ok: bool, ms: int, rate_limited: bool = False):
    if not proxy_url:
        return
    st = _PROXY_STATS.setdefault(proxy_url, {"avg_ms": 200, "cooldown_until": 0.0})
    if ok:
        st["avg_ms"] = int(st["avg_ms"] * 0.7 + ms * 0.3)
    elif rate_limited:
        st["cooldown_until"] = time.time() + PROXY_COOLDOWN_SEC
        st["avg_ms"] = min(5000, st["avg_ms"] + 500)


async def fast_server_get(server: dict, url: str, status_cb=None, stop_check=None, allow_token_rotate: bool = True):
    """
    Turbo Keep-Alive HTTP fetcher with:
    - Speed Mode delay (Turbo 0.05s / Fast 0.25s / Safe 1s)
    - Fastest-Proxy Auto-Router + 2-min Cooldown
    - Multi-Token Auto-Rotator on NOT_ENTITLED / 401
    - Network Sleep Auto-Recovery
    """
    global _CONSECUTIVE_BLOCKS, _CIRCUIT_OPEN_UNTIL
    st = await get_cached_settings()
    profile = SPEED_PROFILES.get(st.get("speed_mode", "turbo"), SPEED_PROFILES["turbo"])
    slug = server.get("slug", "unknown")

    if time.time() < _CIRCUIT_OPEN_UNTIL:
        wait_cb = int(_CIRCUIT_OPEN_UNTIL - time.time())
        if status_cb:
            await status_cb(f"🛡️ Cooldown ({wait_cb}s)...")
        await asyncio.sleep(min(wait_cb, 20))

    dmin, dmax = profile["delay_min"], profile["delay_max"]
    if dmax > 0:
        await asyncio.sleep(random.uniform(dmin, dmax))

    sess = await get_shared_session()
    variants = _build_token_variants(server) if allow_token_rotate else [{"headers": server.get("headers") or {}, "cookies": server.get("cookies") or {}}]

    for v_idx, variant in enumerate(variants):
        target_headers = _compose_headers(variant)
        is_last_variant = (v_idx == len(variants) - 1)

        for attempt in range(len(RETRY_BACKOFF) + 1):
            if stop_check and stop_check():
                return None
            proxy_url = _pick_fastest_proxy(server, st)
            req_url = proxy_url if proxy_url else url
            req_params = {"url": url} if proxy_url else None
            send_headers = (
                {"User-Agent": target_headers.get("User-Agent", _UA_POOL[0]), "X-Target-Headers": json.dumps(target_headers)}
                if proxy_url
                else target_headers
            )
            t0 = time.monotonic()
            try:
                async with sess.get(req_url, params=req_params, headers=send_headers) as resp:
                    ms = int((time.monotonic() - t0) * 1000)
                    if resp.status == 200:
                        _CONSECUTIVE_BLOCKS = 0
                        _update_proxy_metrics(proxy_url, True, ms)
                        try:
                            return await resp.json(content_type=None)
                        except Exception as je:
                            txt = await resp.text()
                            await log_error("API", f"Invalid JSON from {slug}", f"{je} | {txt[:200]}", slug)
                            return {"_http_error": True}

                    if resp.status in (401, 403, 404, 429, 500, 502, 503, 504):
                        err_body = (await resp.text())[:280]
                        is_json_err = err_body.lstrip().startswith("{")

                        # Token Rotation on NOT_ENTITLED / 401 if backup tokens exist
                        if (resp.status == 401 or "NOT_ENTITLED" in err_body) and not is_last_variant:
                            break  # try next backup token immediately

                        await log_error("PROXY" if proxy_url else "API", f"HTTP {resp.status} on {slug}", f"{url} | BODY: {err_body}", slug)

                        if resp.status == 403 and is_json_err:
                            return {"_not_entitled": True} if "NOT_ENTITLED" in err_body else {"_http_error": True}
                        if resp.status == 404:
                            return {"_http_error": True}

                        _update_proxy_metrics(proxy_url, False, ms, rate_limited=(resp.status in (403, 429)))
                        _CONSECUTIVE_BLOCKS += 1
                        if _CONSECUTIVE_BLOCKS >= CIRCUIT_BREAKER_THRESHOLD:
                            _CIRCUIT_OPEN_UNTIL = time.time() + CIRCUIT_BREAKER_COOLDOWN_SEC
                            _CONSECUTIVE_BLOCKS = 0
                            await log_error("PROXY" if proxy_url else "API", f"Circuit Breaker ({CIRCUIT_BREAKER_COOLDOWN_SEC}s)", url, slug)
                            return {"_http_error": True}

                        if attempt < len(RETRY_BACKOFF):
                            await asyncio.sleep(RETRY_BACKOFF[attempt] + random.uniform(0.5, 1.5))
                            continue
                    return {"_http_error": True}
            except (aiohttp.ClientError, asyncio.TimeoutError) as ne:
                _update_proxy_metrics(proxy_url, False, 5000, rate_limited=True)
                await log_error("API", f"Network drop on {slug}: {ne}", url, slug)
                if not await wait_for_network_recovery(status_cb=status_cb, stop_check=stop_check):
                    return None
            except Exception as e:
                await log_error("API", f"Err on {slug}: {e}", url, slug)
                if attempt < len(RETRY_BACKOFF):
                    await asyncio.sleep(RETRY_BACKOFF[attempt])
                else:
                    return {"_http_error": True}
    return {"_http_error": True}


async def fetch_server_batches(server_slug: str) -> list:
    server = await get_server(server_slug)
    if not server:
        return []
    res = await fast_server_get(server, _format_endpoint(server, "batches"))
    if not res or res.get("_http_error") or res.get("_not_entitled"):
        return []
    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
    raw_list = extract_json_path(res, paths.get("batches_list", "batches"), [])
    if not isinstance(raw_list, list):
        return []
    return [
        {
            "id": str(extract_json_path(item, paths.get("batch_id", "id"), "")),
            "title": str(extract_json_path(item, paths.get("batch_title", "title"), "Untitled")),
            "thumbnail": str(extract_json_path(item, paths.get("batch_thumb", "thumbnail"), "") or ""),
        }
        for item in raw_list
    ]


async def fetch_server_paginated(server: dict, ep_key: str, course_id: str, subject_id: str = "", chapter_id: str = "", status_cb=None, stop_check=None) -> list:
    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
    items, cursor, seen = [], None, set()
    while True:
        if stop_check and stop_check():
            break
        url = _format_endpoint(server, ep_key, course_id=course_id, subject_id=subject_id, chapter_id=chapter_id, cursor=cursor or "")
        res = await fast_server_get(server, url, status_cb=status_cb, stop_check=stop_check)
        if not res or res.get("_http_error") or res.get("_not_entitled"):
            break
        batch = extract_json_path(res, paths.get("items_list", "data.items"), [])
        if not isinstance(batch, list):
            break
        for raw in batch:
            items.append({
                "id": str(extract_json_path(raw, paths.get("item_id", "id"), "")),
                "title": str(extract_json_path(raw, paths.get("item_title", "title"), "")),
                "thumbnailUrl": str(extract_json_path(raw, paths.get("item_thumb", "thumbnailUrl"), "") or ""),
                "lessonCount": int(raw.get("lessonCount") or 0) if isinstance(raw, dict) else 0,
                "raw": raw,
            })
        nxt = extract_json_path(res, paths.get("next_cursor", "data.nextCursor"))
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cursor = nxt
    return items


async def fetch_server_play(server: dict, course_id: str, lesson_id: str, status_cb=None, stop_check=None) -> dict:
    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
    url = _format_endpoint(server, "play", course_id=course_id, lesson_id=lesson_id)
    res = await fast_server_get(server, url, status_cb=status_cb, stop_check=stop_check)
    if not res:
        return {"_http_error": True}
    if res.get("_not_entitled"):
        return {"_not_entitled": True}
    if res.get("_http_error"):
        return {"_http_error": True}
    video_url = extract_json_path(res, paths.get("video_url", "video.url"), "") or ""
    raw_pdfs = extract_json_path(res, paths.get("pdfs_list", "pdfs"), []) or []
    pdfs = []
    if isinstance(raw_pdfs, list):
        for p in raw_pdfs:
            if isinstance(p, dict):
                pdfs.append({
                    "title": str(extract_json_path(p, paths.get("pdf_title", "title"), "") or ""),
                    "url": str(extract_json_path(p, paths.get("pdf_url", "url"), "") or ""),
                })
    thumb = extract_json_path(res, paths.get("play_thumb", "thumbnailUrl"), "") or ""
    return {"video_url": str(video_url), "pdfs": pdfs, "thumbnail": str(thumb)}


async def test_server_connection(server: dict) -> dict:
    t0 = time.monotonic()
    url = _format_endpoint(server, "batches")
    headers = _compose_headers({"headers": server.get("headers") or {}, "cookies": server.get("cookies") or {}})
    st = await get_settings()
    proxy_url = _pick_fastest_proxy(server, st)
    req_url = proxy_url if proxy_url else url
    req_params = {"url": url} if proxy_url else None
    send_headers = {"User-Agent": headers.get("User-Agent", _UA_POOL[0]), "X-Target-Headers": json.dumps(headers)} if proxy_url else headers
    sess = await get_shared_session()
    try:
        async with sess.get(req_url, params=req_params, headers=send_headers, timeout=20) as resp:
            ms = int((time.monotonic() - t0) * 1000)
            text = await resp.text()
            sample_count, ok = 0, (resp.status == 200)
            if ok:
                try:
                    data = json.loads(text)
                    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
                    lst = extract_json_path(data, paths.get("batches_list", "batches"), [])
                    sample_count = len(lst) if isinstance(lst, list) else 0
                except Exception:
                    ok = False
            await record_uptime_ping("server", server.get("slug", "unknown"), ok, ms)
            return {"ok": ok, "via": proxy_url or "Direct", "http_status": resp.status, "latency_ms": ms, "batches_detected": sample_count, "tested_url": url, "preview": text[:240]}
    except Exception as e:
        await record_uptime_ping("server", server.get("slug", "unknown"), False, 0)
        return {"ok": False, "via": proxy_url or "Direct", "http_status": 0, "latency_ms": 0, "error": str(e), "tested_url": url}


async def test_all_proxies() -> list:
    st = await get_settings()
    raw_urls = [normalize_proxy_url(u) for u in (st.get("cf_worker_urls") or []) if str(u).strip()]
    if raw_urls != (st.get("cf_worker_urls") or []):
        await update_setting("cf_worker_urls", raw_urls)
    results, disabled = [], []
    sess = await get_shared_session()
    for u in raw_urls:
        t0 = time.monotonic()
        try:
            async with sess.get(u, timeout=12) as r:
                ms = int((time.monotonic() - t0) * 1000)
                healthy = r.status == 200
                if not healthy:
                    disabled.append(u)
                _update_proxy_metrics(u, healthy, ms, rate_limited=not healthy)
                await record_uptime_ping("proxy", u, healthy, ms)
                results.append({"url": u, "ok": healthy, "status": r.status, "latency_ms": ms})
        except Exception as e:
            disabled.append(u)
            await record_uptime_ping("proxy", u, False, 0)
            results.append({"url": u, "ok": False, "status": 0, "latency_ms": 0, "error": str(e)})
    await update_setting("disabled_workers", disabled)
    return results


async def audit_course_links(server_slug: str, tree: dict) -> dict:
    server = await get_server(server_slug)
    headers = _compose_headers({"headers": (server or {}).get("headers") or {}, "cookies": (server or {}).get("cookies") or {}})
    sess = await get_shared_session()
    sem = asyncio.Semaphore(10)
    broken = []
    pairs = []
    for s in (tree.get("subjects") or []):
        for c in (s.get("chapters") or []):
            for l in (c.get("lessons") or []):
                if l.get("video_url"):
                    pairs.append((s["id"], c["id"], l["id"], l.get("title", ""), "video", l["video_url"]))
                for p in (l.get("pdfs") or []):
                    if p.get("url"):
                        pairs.append((s["id"], c["id"], l["id"], l.get("title", ""), "pdf", p["url"]))

    async def check_one(item):
        sid, chid, lid, title, kind, u = item
        async with sem:
            try:
                async with sess.head(u, headers=headers, timeout=10, allow_redirects=True) as r:
                    if r.status >= 400:
                        broken.append({"subject_id": sid, "chapter_id": chid, "lesson_id": lid, "title": title, "type": kind, "status": r.status, "url": u})
            except Exception as e:
                broken.append({"subject_id": sid, "chapter_id": chid, "lesson_id": lid, "title": title, "type": kind, "status": 0, "url": u, "error": str(e)})

    await asyncio.gather(*(check_one(x) for x in pairs))
    return {"checked": len(pairs), "broken_count": len(broken), "broken": broken}
