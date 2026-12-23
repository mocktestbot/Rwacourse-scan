import json
import time
import base64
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
_BATCH_DETAIL_CACHE = {}  # {(slug, course_id): {"ts": float, "data": dict}}
_ASTRA_YT_FLAG_CACHE = {}  # {(slug, course_id, lesson_id): int}

_ASTRA_DEFAULT_KEY = "sa:2026:v2"

_RESERVED_EXTRA_KEYS = {
    "http_method",
    "post_bodies",
    "xor_key",
    "keycheck_url",
    "keygen_url",
    "unlock_url",
    "handshake_url",
    "encryption",
    "rpc_method",
    "rpc_payload_schema",
}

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


def _abs_url(server: dict, url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    base = (server.get("base_url") or "").rstrip("/")
    if not base:
        return u
    return f"{base}{u}" if u.startswith("/") else f"{base}/{u}"


# ================= STUDY ASTRA XOR + BASE64URL CODEC =================
def _astra_key_bytes(server: dict) -> bytes:
    extra = server.get("extra_params") or {}
    key = str(extra.get("xor_key") or server.get("xor_key") or _ASTRA_DEFAULT_KEY)
    return key.encode("utf-8")


def _astra_encode(payload: dict, key_bytes: bytes) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    klen = len(key_bytes)
    out = bytes(b ^ key_bytes[i % klen] ^ ((i * 31) & 0xFF) for i, b in enumerate(raw))
    return base64.urlsafe_b64encode(out).decode("ascii").rstrip("=")


def _astra_decode(encoded: str, key_bytes: bytes):
    s = str(encoded or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    raw = base64.urlsafe_b64decode(s + pad)
    klen = len(key_bytes)
    out = bytes(b ^ key_bytes[i % klen] ^ ((i * 31) & 0xFF) for i, b in enumerate(raw))
    return json.loads(out.decode("utf-8"))


def _astra_rpc_body(server: dict, action: str, params: dict = None) -> dict:
    payload = {"a": action}
    if params:
        payload.update(params)
    payload["n"] = int(time.time() * 1000)
    return {"p": _astra_encode(payload, _astra_key_bytes(server))}


async def _astra_rpc_call(server: dict, action: str, params: dict = None, status_cb=None, stop_check=None):
    url = _format_endpoint(server, "batches")
    body = _astra_rpc_body(server, action, params)
    res = await fast_server_request(
        server, url, method="POST", json_body=body,
        status_cb=status_cb, stop_check=stop_check,
    )
    if not res or not isinstance(res, dict):
        return {"_http_error": True}
    if res.get("_http_error") or res.get("_not_entitled"):
        return res
    key_b = _astra_key_bytes(server)
    if isinstance(res.get("d"), str):
        try:
            return _astra_decode(res["d"], key_b)
        except Exception as e:
            await log_error("API", f"Astra decode failed ({action}): {e}", "", server.get("slug", ""))
            return {"_http_error": True}
    if isinstance(res.get("e"), str):
        try:
            err_obj = _astra_decode(res["e"], key_b)
            err_msg = str((err_obj or {}).get("error") or err_obj)
            await log_error("API", f"Astra RPC error ({action}): {err_msg}", "", server.get("slug", ""))
        except Exception:
            pass
        return {"_http_error": True}
    return res


def _resolve_adapter(server: dict) -> str:
    adapter = (server.get("adapter_type") or "rwa_php").strip().lower()
    if adapter in ("", "rwa_php"):
        base = str(server.get("base_url") or "").lower()
        ep_batches = str((server.get("endpoints") or {}).get("batches") or "").lower()
        hdrs = {str(k).lower(): str(v) for k, v in (server.get("headers") or {}).items()}
        extra = server.get("extra_params") or {}
        if (
            "rwa-astra.ai.studio" in base
            or "rwa-astra.ai.studio" in ep_batches
            or hdrs.get("x-sa-req") == "1"
            or bool(extra.get("xor_key"))
        ):
            return "studyastra_xor"
    return adapter or "rwa_php"


def _resolve_http_method(server: dict, ep_key: str) -> str:
    adapter = _resolve_adapter(server)
    if adapter == "studyastra_xor":
        return "POST"
    extra = server.get("extra_params") or {}
    m = (
        (server.get("endpoint_methods") or {}).get(ep_key)
        or server.get("http_method")
        or extra.get("http_method")
        or extra.get("rpc_method")
        or ("POST" if adapter == "post_json" else "GET")
    )
    return str(m).strip().upper() or "GET"


def _render_template_obj(obj, vals: dict):
    if isinstance(obj, str):
        try:
            return obj.format(**vals)
        except Exception:
            return obj
    if isinstance(obj, list):
        return [_render_template_obj(x, vals) for x in obj]
    if isinstance(obj, dict):
        return {k: _render_template_obj(v, vals) for k, v in obj.items()}
    return obj


def _build_post_body(server: dict, ep_key: str, **kwargs):
    bodies = server.get("post_bodies") or (server.get("extra_params") or {}).get("post_bodies") or {}
    if not isinstance(bodies, dict) or ep_key not in bodies:
        return None
    vals = {
        "base_url": (server.get("base_url") or "").rstrip("/"),
        "course_id": str(kwargs.get("course_id", "")),
        "subject_id": str(kwargs.get("subject_id", "")),
        "chapter_id": str(kwargs.get("chapter_id", "")),
        "lesson_id": str(kwargs.get("lesson_id", "")),
        "cursor": str(kwargs.get("cursor", "")),
    }
    return _render_template_obj(bodies[ep_key], vals)


def build_server_template_json() -> dict:
    tpl = dict(DEFAULT_RWA_SERVER)
    tpl["slug"] = "my_custom_server"
    tpl["name"] = "My Custom Coaching Server"
    tpl["http_method"] = "GET"
    tpl["post_bodies"] = {}
    tpl["_instructions"] = (
        "Fill server details & upload in Admin Panel -> Multi-Server Manager. "
        "adapter_type supports: 'rwa_php' (default GET), 'studyastra_xor' (rwa-astra POST /x XOR RPC), "
        "'post_json' (generic POST JSON), and 'selectionway_proxy' (single batch-details API). "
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
    cleaned.setdefault("post_bodies", {})
    cleaned.setdefault("additional_links", {})
    cleaned.setdefault("endpoints", dict(DEFAULT_RWA_SERVER["endpoints"]))
    cleaned.setdefault("response_paths", dict(DEFAULT_RWA_SERVER["response_paths"]))
    cleaned["adapter_type"] = _resolve_adapter(cleaned)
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
    # Never append reserved/control keys (like http_method, post_bodies, xor_key, keygen_url) as query params
    extra = {
        k: v for k, v in (server.get("extra_params") or {}).items()
        if k not in _RESERVED_EXTRA_KEYS and not str(k).startswith("_") and not isinstance(v, (dict, list))
    }
    if kwargs.get("cursor") and "{cursor}" not in tpl and _resolve_http_method(server, ep_key) == "GET":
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


def _compose_headers(variant: dict, method: str = "GET", adapter: str = "rwa_php", base_url: str = "") -> dict:
    h = dict(variant.get("headers") or {})
    lower_keys = {str(k).lower() for k in h}
    def _setd(k, v):
        if k.lower() not in lower_keys:
            h[k] = v
            lower_keys.add(k.lower())
    _setd("User-Agent", random.choice(_UA_POOL))
    _setd("Accept", "application/json" if method == "POST" else "*/*")
    if method == "POST":
        _setd("Content-Type", "application/json")
    if adapter == "studyastra_xor":
        _setd("x-sa-req", "1")
        clean_base = (base_url or "").rstrip("/")
        if clean_base:
            _setd("Origin", clean_base)
            _setd("Referer", f"{clean_base}/")
    _setd("Accept-Language", "en-IN,en-US;q=0.9,en;q=0.8")
    _setd("Sec-Fetch-Mode", "cors")
    _setd("Sec-Fetch-Site", "same-origin" if adapter == "studyastra_xor" else "cross-site")
    _setd("Sec-Fetch-Dest", "empty")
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


async def fast_server_request(
    server: dict,
    url: str,
    method: str = "GET",
    json_body=None,
    status_cb=None,
    stop_check=None,
    allow_token_rotate: bool = True,
):
    """
    Turbo Keep-Alive HTTP fetcher supporting GET & POST (JSON) with:
    - Speed Mode delay (Turbo / Fast / Safe)
    - Fastest-Proxy Auto-Router + 2-min Cooldown
    - Multi-Token Auto-Rotator on NOT_ENTITLED / 401
    - Network Sleep Auto-Recovery
    """
    global _CONSECUTIVE_BLOCKS, _CIRCUIT_OPEN_UNTIL
    st = await get_cached_settings()
    profile = SPEED_PROFILES.get(st.get("speed_mode", "turbo"), SPEED_PROFILES["turbo"])
    slug = server.get("slug", "unknown")
    adapter = _resolve_adapter(server)
    method = (method or "GET").upper()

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
        target_headers = _compose_headers(variant, method=method, adapter=adapter, base_url=server.get("base_url") or "")
        is_last_variant = (v_idx == len(variants) - 1)

        for attempt in range(len(RETRY_BACKOFF) + 1):
            if stop_check and stop_check():
                return None
            proxy_url = _pick_fastest_proxy(server, st)
            req_url = proxy_url if proxy_url else url
            req_params = {"url": url} if proxy_url else None
            send_headers = (
                {
                    "User-Agent": target_headers.get("User-Agent", _UA_POOL[0]),
                    "X-Target-Headers": json.dumps(target_headers),
                    "X-Target-Method": method,
                }
                if proxy_url
                else target_headers
            )
            req_kwargs = {"params": req_params, "headers": send_headers}
            if method == "POST":
                req_kwargs["json"] = {} if json_body is None else json_body

            t0 = time.monotonic()
            try:
                async with sess.request(method, req_url, **req_kwargs) as resp:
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

                        if (resp.status == 401 or "NOT_ENTITLED" in err_body) and not is_last_variant:
                            break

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


async def fast_server_get(server: dict, url: str, status_cb=None, stop_check=None, allow_token_rotate: bool = True):
    """Backward-compatible GET wrapper."""
    return await fast_server_request(
        server, url, method="GET", json_body=None,
        status_cb=status_cb, stop_check=stop_check, allow_token_rotate=allow_token_rotate,
    )


async def _get_selectionway_batch_details(server: dict, course_id: str, status_cb=None, stop_check=None) -> dict:
    ckey = (server.get("slug", ""), str(course_id))
    now = time.monotonic()
    hit = _BATCH_DETAIL_CACHE.get(ckey)
    if hit and (now - hit["ts"]) < 300.0:
        return hit["data"]
    url = _format_endpoint(server, "subjects", course_id=course_id)
    res = await fast_server_request(server, url, method="GET", status_cb=status_cb, stop_check=stop_check)
    data = (res or {}).get("data") if isinstance(res, dict) else {}
    if not isinstance(data, dict):
        data = {}
    _BATCH_DETAIL_CACHE[ckey] = {"ts": now, "data": data}
    return data


async def fetch_server_batches(server_slug: str) -> list:
    server = await get_server(server_slug)
    if not server:
        return []
    adapter = _resolve_adapter(server)

    if adapter == "studyastra_xor":
        res = await _astra_rpc_call(server, "c")
        if not isinstance(res, list):
            return []
        return [
            {
                "id": str(item.get("id", "")),
                "title": str(item.get("title") or "Untitled"),
                "thumbnail": _abs_url(server, item.get("thumbnail") or ""),
            }
            for item in res if isinstance(item, dict) and item.get("id") is not None
        ]

    method = _resolve_http_method(server, "batches")
    body = _build_post_body(server, "batches") if method == "POST" else None
    res = await fast_server_request(server, _format_endpoint(server, "batches"), method=method, json_body=body)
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
            "thumbnail": _abs_url(server, extract_json_path(item, paths.get("batch_thumb", "thumbnail"), "") or ""),
        }
        for item in raw_list
    ]


async def fetch_server_paginated(server: dict, ep_key: str, course_id: str, subject_id: str = "", chapter_id: str = "", status_cb=None, stop_check=None) -> list:
    adapter = _resolve_adapter(server)
    slug = server.get("slug", "")

    # Dedicated adapter for Study Astra XOR RPC (rwa-astra.ai.studio/x)
    if adapter == "studyastra_xor":
        if ep_key == "subjects":
            res = await _astra_rpc_call(server, "m", {"cid": str(course_id)}, status_cb=status_cb, stop_check=stop_check)
            data = res.get("data") if isinstance(res, dict) else []
            if not isinstance(data, list):
                return []
            return [
                {
                    "id": str(raw.get("subjectid") or raw.get("id") or ""),
                    "title": str(raw.get("subject_name") or raw.get("title") or ""),
                    "thumbnailUrl": _abs_url(server, raw.get("subject_logo") or raw.get("thumbnail") or ""),
                    "lessonCount": int(raw.get("lesson_count") or 0),
                    "raw": raw,
                }
                for raw in data if isinstance(raw, dict)
            ]
        if ep_key == "chapters":
            res = await _astra_rpc_call(server, "u", {"cid": str(course_id), "sid": str(subject_id), "s": -3}, status_cb=status_cb, stop_check=stop_check)
            data = res.get("data") if isinstance(res, dict) else []
            if not isinstance(data, list):
                return []
            return [
                {
                    "id": str(raw.get("topicid") or raw.get("id") or ""),
                    "title": str(raw.get("topic_name") or raw.get("title") or ""),
                    "thumbnailUrl": "",
                    "lessonCount": int(raw.get("lesson_count") or 0),
                    "raw": raw,
                }
                for raw in data if isinstance(raw, dict)
            ]
        if ep_key == "lessons":
            res = await _astra_rpc_call(server, "i", {"cid": str(course_id), "sid": str(subject_id), "tid": str(chapter_id), "s": -1}, status_cb=status_cb, stop_check=stop_check)
            data = res.get("data") if isinstance(res, dict) else []
            if not isinstance(data, list):
                return []
            out = []
            for raw in data:
                if not isinstance(raw, dict):
                    continue
                lid = str(raw.get("id") or "")
                yt_flag = 1 if raw.get("ytFlag") else 0
                if lid:
                    _ASTRA_YT_FLAG_CACHE[(slug, str(course_id), lid)] = yt_flag
                mtype = str(raw.get("material_type") or "").upper()
                has_vid = bool(raw.get("has_video", mtype != "PDF"))
                pdf_cnt = int(raw.get("pdf_count") or (1 if mtype == "PDF" else 0))
                dur_sec = int(raw.get("duration") or raw.get("durationSeconds") or 0)
                out.append({
                    "id": lid,
                    "title": str(raw.get("Title") or raw.get("title") or ""),
                    "thumbnailUrl": _abs_url(server, raw.get("thumbnail") or ""),
                    "lessonCount": 1,
                    "raw": {
                        **raw,
                        "hasVideo": has_vid,
                        "pdfCount": pdf_cnt,
                        "durationSeconds": dur_sec,
                    },
                })
            return out
        return []

    # Dedicated adapter for Selection Way / MRB single batch-details API
    if adapter == "selectionway_proxy":
        data = await _get_selectionway_batch_details(server, course_id, status_cb=status_cb, stop_check=stop_check)
        topics = data.get("topics") or []
        classes = data.get("classes") or []
        if ep_key == "subjects":
            if not topics and classes:
                names = []
                for c in classes:
                    t = (c.get("topic") or "General").strip()
                    if t not in names:
                        names.append(t)
                topics = [{"name": n, "count": sum(1 for c in classes if (c.get("topic") or "General").strip() == n), "thumbnail": ""} for n in names]
            return [
                {
                    "id": str(t.get("name") or f"topic_{i}"),
                    "title": str(t.get("name") or f"Topic {i}"),
                    "thumbnailUrl": _abs_url(server, t.get("thumbnail") or ""),
                    "lessonCount": int(t.get("count") or 0),
                    "raw": t,
                }
                for i, t in enumerate(topics, 1)
            ]
        if ep_key == "chapters":
            cnt = sum(1 for c in classes if (c.get("topic") or "General").strip() == str(subject_id))
            return [{"id": str(subject_id), "title": str(subject_id), "thumbnailUrl": "", "lessonCount": cnt, "raw": {}}]
        if ep_key == "lessons":
            out = []
            for c in classes:
                if (c.get("topic") or "General").strip() != str(subject_id):
                    continue
                out.append({
                    "id": str(c.get("id") or ""),
                    "title": str(c.get("title") or ""),
                    "thumbnailUrl": _abs_url(server, c.get("thumbnail") or ""),
                    "lessonCount": 1,
                    "raw": {"hasVideo": True, "pdfCount": 1, **c},
                })
            return out
        return []

    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
    method = _resolve_http_method(server, ep_key)
    items, cursor, seen = [], None, set()
    while True:
        if stop_check and stop_check():
            break
        url = _format_endpoint(server, ep_key, course_id=course_id, subject_id=subject_id, chapter_id=chapter_id, cursor=cursor or "")
        body = _build_post_body(server, ep_key, course_id=course_id, subject_id=subject_id, chapter_id=chapter_id, cursor=cursor or "") if method == "POST" else None
        res = await fast_server_request(server, url, method=method, json_body=body, status_cb=status_cb, stop_check=stop_check)
        if not res or res.get("_http_error") or res.get("_not_entitled"):
            break
        batch = extract_json_path(res, paths.get("items_list", "data.items"), [])
        if not isinstance(batch, list):
            break
        for raw in batch:
            items.append({
                "id": str(extract_json_path(raw, paths.get("item_id", "id"), "")),
                "title": str(extract_json_path(raw, paths.get("item_title", "title"), "")),
                "thumbnailUrl": _abs_url(server, extract_json_path(raw, paths.get("item_thumb", "thumbnailUrl"), "") or ""),
                "lessonCount": int(raw.get("lessonCount") or 0) if isinstance(raw, dict) else 0,
                "raw": raw,
            })
        nxt_path = paths.get("next_cursor", "data.nextCursor")
        nxt = extract_json_path(res, nxt_path) if nxt_path else None
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cursor = nxt
    return items


async def fetch_server_play(server: dict, course_id: str, lesson_id: str, status_cb=None, stop_check=None) -> dict:
    adapter = _resolve_adapter(server)
    slug = server.get("slug", "")

    if adapter == "studyastra_xor":
        yt_flag = _ASTRA_YT_FLAG_CACHE.get((slug, str(course_id), str(lesson_id)), 0)
        res = await _astra_rpc_call(
            server, "md", {"cid": str(course_id), "vid": str(lesson_id), "f": yt_flag},
            status_cb=status_cb, stop_check=stop_check,
        )
        # Fallback retry with f=1 if f=0 returned no data (e.g. direct lesson recheck without cached ytFlag)
        if isinstance(res, dict) and not res.get("data") and not res.get("_not_entitled") and yt_flag == 0:
            alt = await _astra_rpc_call(
                server, "md", {"cid": str(course_id), "vid": str(lesson_id), "f": 1},
                status_cb=status_cb, stop_check=stop_check,
            )
            if isinstance(alt, dict) and alt.get("data"):
                res = alt

        if not res or not isinstance(res, dict):
            return {"_http_error": True}
        if res.get("_not_entitled"):
            return {"_not_entitled": True}
        if res.get("_http_error"):
            return {"_http_error": True}

        data = res.get("data")
        if not isinstance(data, dict):
            return {"_http_error": True}

        qualities = data.get("qualities") or []
        raw_video = data.get("directUrl") or (qualities[0].get("url") if qualities and isinstance(qualities[0], dict) else "") or ""
        video_url = _abs_url(server, raw_video)

        seen_pdfs = set()
        pdfs = []
        base_title = str(data.get("title") or "Class Notes").strip()

        def _add_pdf(u, t):
            u_str = str(u or "").strip()
            if not u_str or u_str in seen_pdfs:
                return
            seen_pdfs.add(u_str)
            full_u = _abs_url(server, u_str)
            if u_str.startswith("/m/d/") and "?" not in full_u:
                full_u = f"{full_u}?dl=1"
            pdfs.append({"title": str(t or base_title or "Class Notes").strip(), "url": full_u})

        if isinstance(data.get("pdfs"), list):
            for p in data["pdfs"]:
                if isinstance(p, dict):
                    _add_pdf(p.get("url"), p.get("title"))
        _add_pdf(data.get("pdf1"), base_title)
        _add_pdf(data.get("pdf2"), f"{base_title} (Part 2)")

        thumb = _abs_url(server, data.get("thumbnail") or "")
        return {"video_url": str(video_url), "pdfs": pdfs, "thumbnail": str(thumb)}

    paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
    method = _resolve_http_method(server, "play")
    url = _format_endpoint(server, "play", course_id=course_id, lesson_id=lesson_id)
    body = _build_post_body(server, "play", course_id=course_id, lesson_id=lesson_id) if method == "POST" else None
    res = await fast_server_request(server, url, method=method, json_body=body, status_cb=status_cb, stop_check=stop_check)
    if not res:
        return {"_http_error": True}
    if res.get("_not_entitled"):
        return {"_not_entitled": True}
    if res.get("_http_error"):
        return {"_http_error": True}
    video_url = _abs_url(server, extract_json_path(res, paths.get("video_url", "video.url"), "") or "")
    raw_pdfs = extract_json_path(res, paths.get("pdfs_list", "pdfs"), []) or []
    pdfs = []
    if isinstance(raw_pdfs, list):
        for p in raw_pdfs:
            if isinstance(p, dict):
                pdfs.append({
                    "title": str(extract_json_path(p, paths.get("pdf_title", "title"), "") or ""),
                    "url": _abs_url(server, extract_json_path(p, paths.get("pdf_url", "url"), "") or ""),
                })
    thumb_path = paths.get("play_thumb", "thumbnailUrl")
    thumb = _abs_url(server, extract_json_path(res, thumb_path, "") or "") if thumb_path else ""
    return {"video_url": str(video_url), "pdfs": pdfs, "thumbnail": str(thumb)}


async def test_server_connection(server: dict) -> dict:
    t0 = time.monotonic()
    adapter = _resolve_adapter(server)
    method = _resolve_http_method(server, "batches")
    url = _format_endpoint(server, "batches")
    if adapter == "studyastra_xor":
        body = _astra_rpc_body(server, "c")
    else:
        body = _build_post_body(server, "batches") if method == "POST" else None
    headers = _compose_headers({"headers": server.get("headers") or {}, "cookies": server.get("cookies") or {}}, method=method, adapter=adapter, base_url=server.get("base_url") or "")
    st = await get_settings()
    proxy_url = _pick_fastest_proxy(server, st)
    req_url = proxy_url if proxy_url else url
    req_params = {"url": url} if proxy_url else None
    send_headers = (
        {"User-Agent": headers.get("User-Agent", _UA_POOL[0]), "X-Target-Headers": json.dumps(headers), "X-Target-Method": method}
        if proxy_url
        else headers
    )
    req_kwargs = {"params": req_params, "headers": send_headers, "timeout": 20}
    if method == "POST":
        req_kwargs["json"] = {} if body is None else body

    sess = await get_shared_session()
    try:
        async with sess.request(method, req_url, **req_kwargs) as resp:
            ms = int((time.monotonic() - t0) * 1000)
            text = await resp.text()
            preview = text[:240]
            sample_count, ok = 0, (resp.status == 200)
            if ok:
                try:
                    data = json.loads(text)
                    if adapter == "studyastra_xor":
                        if isinstance(data, dict) and isinstance(data.get("d"), str):
                            decoded = _astra_decode(data["d"], _astra_key_bytes(server))
                            sample_count = len(decoded) if isinstance(decoded, list) else 0
                            ok = isinstance(decoded, list)
                            preview = json.dumps(decoded[:2], ensure_ascii=False)[:240] if isinstance(decoded, list) else str(decoded)[:240]
                        else:
                            ok = False
                    else:
                        paths = server.get("response_paths") or DEFAULT_RWA_SERVER["response_paths"]
                        lst = extract_json_path(data, paths.get("batches_list", "batches"), [])
                        sample_count = len(lst) if isinstance(lst, list) else 0
                except Exception:
                    ok = False
            await record_uptime_ping("server", server.get("slug", "unknown"), ok, ms)
            return {
                "ok": ok,
                "adapter": adapter,
                "via": proxy_url or "Direct",
                "method": method,
                "http_status": resp.status,
                "latency_ms": ms,
                "batches_detected": sample_count,
                "tested_url": url,
                "preview": preview,
            }
    except Exception as e:
        await record_uptime_ping("server", server.get("slug", "unknown"), False, 0)
        return {"ok": False, "adapter": adapter, "via": proxy_url or "Direct", "method": method, "http_status": 0, "latency_ms": 0, "error": str(e), "tested_url": url}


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
