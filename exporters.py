import os
import re
import json
import html
import secrets
import zipfile
import datetime
from urllib.parse import quote
from config import EXPORT_TMP_DIR
from db import (
    get_scanned_course,
    get_server,
    dump_dual_vault,
    compute_tree_stats,
    format_duration_hm,
    flush_course_tree,
    scanned_col,
    uploaded_col,
    servers_col,
    settings_col,
    bump_mini_version,
)


def safe_filename(name: str) -> str:
    clean = re.sub(r'[\\/*?:"<>|]+', "_", str(name)).strip()
    return clean[:70] or "export"


def _maybe_playable(url: str, link_mode: str = "original", hls_base: str = "") -> str:
    if not url or link_mode != "playable":
        return url
    if "rojgarwithankit.co.in" in url and hls_base and ".m3u8" in url.lower():
        return f"{hls_base.rstrip('/')}/hls.php?url={quote(url, safe='')}"
    return url


def build_tree_and_flat_txt(
    tree: dict,
    server_name: str = "",
    batch_status: str = "live",
    link_mode: str = "original",
    hls_base: str = "https://rwa.studybeepro.site",
) -> tuple:
    """
    On-the-fly TXT generator (512MB Space Saver — no redundant TXT stored in MongoDB).
    Supports link_mode='original' or link_mode='playable' (hls.php ready-to-play).
    """
    cid = tree.get("course_id", "")
    title = tree.get("title", "Untitled Batch")
    c_thumb = tree.get("thumbnail") or "N/A"
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    st = compute_tree_stats(tree)

    tree_lines = [
        "=" * 78,
        f"SERVER          : {server_name}",
        f"BATCH NAME      : {title}",
        f"BATCH ID        : {cid}",
        f"STATUS          : {batch_status.upper()}",
        f"LINK MODE       : {link_mode.upper()}",
        f"BATCH THUMBNAIL : {c_thumb}",
        f"TOTAL SUBJECTS  : {st['subjects']} Subjects | {st['chapters']} Topics",
        f"TOTAL VIDEOS    : {st['videos']} | TOTAL PDFS: {st['pdfs']}",
        f"TOTAL TIMING    : {st['total_timing']}",
        f"EXPORTED AT     : {now_str}",
        "=" * 78,
        "",
    ]
    flat_lines = []
    class_no = 0

    for s_idx, sub in enumerate(tree.get("subjects", []), 1):
        s_title = sub.get("title", "")
        s_thumb = sub.get("thumbnail") or "N/A"
        tree_lines.append(f"[SUBJECT {s_idx:02d}] {s_title} (ID: {sub.get('id')})")
        tree_lines.append(f"  Subject Thumbnail : {s_thumb}")

        for c_idx, chap in enumerate(sub.get("chapters", []), 1):
            c_title = chap.get("title", "")
            tree_lines.append(f"  └── [TOPIC {c_idx:02d}] {c_title} (ID: {chap.get('id')})")

            for les in chap.get("lessons", []):
                class_no += 1
                l_title = les.get("title", "")
                l_thumb = les.get("thumbnail") or "N/A"
                vurl = _maybe_playable(les.get("video_url") or "", link_mode, hls_base)
                pdfs = les.get("pdfs") or []

                tree_lines.append(f"        ├── [CLASS {class_no:03d}] {l_title} (ID: {les.get('id')})")
                tree_lines.append(f"        │     ├── Thumbnail     : {l_thumb}")
                if vurl:
                    tree_lines.append(f"        │     ├── Playlist M3U8 : {vurl}")
                    flat_lines.append(f"[{s_title}] [{c_title}] {class_no:03d} - {l_title} : {vurl}")
                else:
                    tree_lines.append("        │     ├── Playlist M3U8 : None")

                if pdfs:
                    for p_i, p in enumerate(pdfs, 1):
                        p_title = p.get("title") or f"PDF {p_i}"
                        p_url = p.get("url") or "N/A"
                        pref = "└──" if p_i == len(pdfs) else "├──"
                        tree_lines.append(f"        │     {pref} PDF {p_i} ({p_title}) : {p_url}")
                        if p_url != "N/A":
                            flat_lines.append(f"[{s_title}] [{c_title}] {class_no:03d} - {p_title} (PDF) : {p_url}")
                else:
                    tree_lines.append("        │     └── PDFs          : None")
                tree_lines.append("        │")
        tree_lines.append("")

    tree_lines.append("=" * 78)
    tree_lines.append(
        f"SUMMARY: {st['subjects']} Subjects | {st['chapters']} Topics | "
        f"{st['videos']} Videos | {st['pdfs']} PDFs | Total Timing: {st['total_timing']}"
    )
    tree_lines.append("=" * 78)
    return "\n".join(tree_lines), "\n".join(flat_lines)


def build_m3u_playlist(tree: dict, link_mode: str = "original", hls_base: str = "https://rwa.studybeepro.site") -> str:
    lines = ["#EXTM3U", f"#PLAYLIST:{tree.get('title', 'Course')}"]
    idx = 0
    for s in tree.get("subjects", []):
        for c in s.get("chapters", []):
            for l in c.get("lessons", []):
                v = _maybe_playable(l.get("video_url") or "", link_mode, hls_base)
                if v:
                    idx += 1
                    lines.append(f"#EXTINF:{int(l.get('duration') or -1)},[{idx:03d}] {s.get('title')} - {l.get('title')}")
                    lines.append(v)
    return "\n".join(lines)


def build_offline_html(tree: dict, server_name: str = "") -> str:
    title = html.escape(tree.get("title", "Course"))
    c_thumb = html.escape(tree.get("thumbnail") or "")
    st = compute_tree_stats(tree)
    sections = []
    for s in tree.get("subjects", []):
        chaps_html = []
        for c in s.get("chapters", []):
            les_html = []
            for idx, l in enumerate(c.get("lessons", []), 1):
                v = l.get("video_url") or ""
                v_btn = f'<a class="btn vid" href="{html.escape(v)}" target="_blank">▶ Playlist M3U8</a>' if v else ""
                p_btns = "".join(f'<a class="btn pdf" href="{html.escape(p.get("url",""))}" target="_blank">📄 PDF {i}</a>' for i, p in enumerate(l.get("pdfs") or [], 1))
                les_html.append(f'<div class="les"><span>{idx:02d}. {html.escape(l.get("title",""))}</span><div>{v_btn}{p_btns}</div></div>')
            chaps_html.append(f'<details><summary>📂 {html.escape(c.get("title",""))} ({len(c.get("lessons",[]))})</summary>{"".join(les_html)}</details>')
        sections.append(f'<div class="sub"><h2>📚 {html.escape(s.get("title",""))}</h2>{"".join(chaps_html)}</div>')

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
body{{font-family:system-ui,sans-serif;background:linear-gradient(160deg,#bae6fd,#e0f2fe);color:#0f172a;margin:0;padding:18px;max-width:960px;margin:auto}}
.hdr{{display:flex;gap:16px;align-items:center;background:#fff;padding:16px;border-radius:18px;margin-bottom:18px;box-shadow:0 8px 0 #7dd3fc}}
.hdr img{{width:90px;height:60px;object-fit:cover;border-radius:10px}}
.sub{{background:#fff;padding:14px;border-radius:16px;margin-bottom:14px;box-shadow:0 5px 0 #bae6fd}}
details{{background:#f0f9ff;padding:10px;border-radius:10px;margin:8px 0;border:1px solid #bae6fd}}
summary{{cursor:pointer;font-weight:700;color:#0284c7}}
.les{{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #e0f2fe;gap:10px;flex-wrap:wrap}}
.btn{{text-decoration:none;padding:5px 10px;border-radius:8px;font-size:12px;font-weight:700;margin-left:6px;color:#fff}}
.vid{{background:#0284c7}}.pdf{{background:#059669}}
</style></head><body>
<div class="hdr">{f'<img src="{c_thumb}">' if c_thumb else ''}<div><h1 style="margin:0;font-size:20px">{title}</h1><small>{html.escape(server_name)} • {st['subjects']} Sub • {st['videos']} Vid • {st['pdfs']} PDF • {st['total_timing']}</small></div></div>
{"".join(sections)}
</body></html>"""


def format_rich_txt_caption(doc: dict, server_name: str = "") -> str:
    """Exact Batch Archive Caption with Total Subjects, Total Videos, Total PDFs, and Total Timing."""
    st = doc.get("stats") or {}
    status = "🔴 LIVE" if doc.get("batch_status", "live") == "live" else "📼 RECORDED"
    timing = st.get("total_timing") or format_duration_hm(st.get("total_duration_sec", 0))
    upd = (doc.get("updated_at") or "")[:16].replace("T", " ")
    return (
        f"╔═══════════════════════════════╗\n"
        f"  📚 **BATCH DETAILS & ARCHIVE**\n"
        f"╚═══════════════════════════════╝\n"
        f"🎓 **Batch Name:** {doc.get('title', 'Untitled Batch')}\n"
        f"🌐 **Server:** `{server_name or doc.get('server_slug')}` (ID: `{doc.get('course_id')}`)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📂 **Total Subjects:** `{st.get('subjects', 0)}` (`{st.get('chapters', 0)}` Topics)\n"
        f"🎬 **Total Videos:** `{st.get('videos', 0)}`\n"
        f"📑 **Total PDFs:** `{st.get('pdfs', 0)}`\n"
        f"⏱️ **Total Timing:** `{timing}`\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📡 **Status:** {status} | ⭐ **P{doc.get('priority', 3)}**\n"
        f"🕒 **Updated:** `{upd} UTC`"
    )


# ================= DIRECT .TXT TO VAULT IMPORTER =================
def parse_txt_to_tree(txt_content: str, course_title: str, server_slug: str = "custom_txt", course_id: str = "") -> dict:
    """
    Parses BOTH Tree TXT format and Flat `Title : https://...` TXT files
    into a clean Vault course tree ready for Course Mirror & Mini Website!
    """
    cid = course_id.strip() or f"txt_{secrets.token_hex(3)}"
    title = course_title.strip() or f"Imported Batch {cid}"
    subjects_map = {}
    cur_sub = "General"
    cur_chap = "All Classes"

    def ensure_chap(s_name, c_name):
        s_key = s_name.strip() or "General"
        c_key = c_name.strip() or "All Classes"
        if s_key not in subjects_map:
            subjects_map[s_key] = {"id": f"s_{len(subjects_map)+1}", "title": s_key, "thumbnail": "", "chapters": {}}
        chaps = subjects_map[s_key]["chapters"]
        if c_key not in chaps:
            chaps[c_key] = {"id": f"c_{len(chaps)+1}", "title": c_key, "lessons": []}
        return chaps[c_key]

    lesson_seq = 0
    for raw_line in txt_content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_sub = re.match(r"^\[SUBJECT\s*\d*\]\s*(.+?)(?:\s*\(ID:.*\))?$", line, re.I)
        if m_sub:
            cur_sub = m_sub.group(1).strip()
            continue
        m_top = re.search(r"\[TOPIC\s*\d*\]\s*(.+?)(?:\s*\(ID:.*\))?$", line, re.I)
        if m_top:
            cur_chap = m_top.group(1).strip()
            continue

        # Extract any http(s) URL on the line
        url_m = re.search(r"(https?://\S+)", line)
        if not url_m:
            continue
        url = url_m.group(1).rstrip("),;")
        if "Thumbnail" in line:
            continue

        label = line[:url_m.start()].strip(" :-|├└│")
        # Check [Subject] [Topic] prefix in flat TXT
        br = re.findall(r"\[([^\]]+)\]", label)
        s_use, c_use = cur_sub, cur_chap
        if len(br) >= 2:
            s_use, c_use = br[0], br[1]
            label = re.sub(r"\[[^\]]+\]", "", label).strip(" :-")
        elif len(br) == 1:
            s_use = br[0]
            label = re.sub(r"\[[^\]]+\]", "", label).strip(" :-")

        label = re.sub(r"^(?:Playlist M3U8|PDF\s*\d*)\s*[:(]?", "", label, flags=re.I).strip(" ):-")
        chap_node = ensure_chap(s_use, c_use)
        is_pdf = ".pdf" in url.lower() or "(pdf)" in line.lower()

        if is_pdf:
            if chap_node["lessons"] and (not label or label.lower() in chap_node["lessons"][-1]["title"].lower()):
                chap_node["lessons"][-1]["pdfs"].append({"title": label or chap_node["lessons"][-1]["title"], "url": url})
            else:
                lesson_seq += 1
                chap_node["lessons"].append({
                    "id": f"l_{lesson_seq}", "title": label or f"Notes {lesson_seq}",
                    "thumbnail": "", "video_url": "", "pdfs": [{"title": label or f"PDF {lesson_seq}", "url": url}], "duration": 0,
                })
        else:
            lesson_seq += 1
            chap_node["lessons"].append({
                "id": f"l_{lesson_seq}", "title": label or f"Class {lesson_seq}",
                "thumbnail": "", "video_url": url, "pdfs": [], "duration": 0,
            })

    subjects_list = []
    for s in subjects_map.values():
        subjects_list.append({
            "id": s["id"], "title": s["title"], "thumbnail": s["thumbnail"],
            "chapters": list(s["chapters"].values()),
        })

    return {
        "server_slug": server_slug,
        "course_id": cid,
        "title": title,
        "thumbnail": "",
        "subjects": subjects_list,
    }


async def import_txt_into_vault(txt_content: str, course_title: str, server_slug: str = "custom_txt", course_id: str = "") -> dict:
    tree = parse_txt_to_tree(txt_content, course_title, server_slug, course_id)
    stats = await flush_course_tree(server_slug, tree["course_id"], tree, title=tree["title"])
    return {"server_slug": server_slug, "course_id": tree["course_id"], "title": tree["title"], "stats": stats}


async def build_combo_txt(name: str, items: list, link_mode: str = "original") -> str:
    lines = ["=" * 72, f"CUSTOM COMBO BATCH: {name}", "=" * 72, ""]
    idx = 0
    for it in items:
        doc = await get_scanned_course(it["server_slug"], it["course_id"])
        if not doc or not doc.get("tree"):
            continue
        srv = await get_server(it["server_slug"]) or {}
        hbase = srv.get("base_url") or "https://rwa.studybeepro.site"
        target_sid = str(it.get("subject_id") or "")
        for s in doc["tree"].get("subjects", []):
            if target_sid and str(s.get("id")) != target_sid:
                continue
            lines.append(f"\n[SOURCE: {doc.get('title')} | SUBJECT: {s.get('title')}]")
            for c in s.get("chapters", []):
                lines.append(f"  Topic: {c.get('title')}")
                for l in c.get("lessons", []):
                    idx += 1
                    v = _maybe_playable(l.get("video_url") or "", link_mode, hbase)
                    lines.append(f"    {idx:03d}. {l.get('title')} | {v or 'No Video'}")
                    for p in l.get("pdfs") or []:
                        lines.append(f"         PDF: {p.get('title')} -> {p.get('url')}")
    return "\n".join(lines)


async def export_bulk_txt_zip(pairs: list, fmt: str = "tree", link_mode: str = "original") -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    zpath = os.path.join(EXPORT_TMP_DIR, f"bulk_txt_{fmt}_{link_mode}_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for server_slug, course_id in pairs:
            doc = await get_scanned_course(server_slug, course_id)
            if not doc or not doc.get("tree"):
                continue
            srv = await get_server(server_slug) or {}
            t_tr, t_fl = build_tree_and_flat_txt(
                doc["tree"], srv.get("name", server_slug),
                doc.get("batch_status", "live"), link_mode, srv.get("base_url", ""),
            )
            content = t_fl if fmt == "flat" else t_tr
            zf.writestr(f"{server_slug}/{safe_filename(doc.get('title', course_id))}_{course_id}.txt", content)
    return zpath


async def export_dual_vault_zip(server_slug: str = None) -> str:
    p1, p2 = await dump_dual_vault(server_slug)
    servers = [d async for d in servers_col.find({}, {"_id": 0})]
    settings_doc = await settings_col.find_one({"_id": "global"}) or {}
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    zpath = os.path.join(EXPORT_TMP_DIR, f"full_vault_backup_{server_slug or 'all'}_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("part1_scanned_raw_vault.json", json.dumps(p1, ensure_ascii=False, default=str))
        zf.writestr("part2_uploaded_channel_vault.json", json.dumps(p2, ensure_ascii=False, default=str))
        zf.writestr("servers.json", json.dumps(servers, ensure_ascii=False, default=str))
        zf.writestr("settings.json", json.dumps(settings_doc, ensure_ascii=False, default=str))
    return zpath


async def restore_dual_vault_zip(zip_bytes: bytes) -> dict:
    """1-Click Restore from Dual-Vault ZIP backup."""
    import io
    restored_p1 = restored_p2 = restored_srv = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        if "servers.json" in names:
            for s in json.loads(zf.read("servers.json").decode("utf-8")):
                if s.get("slug"):
                    await servers_col.update_one({"slug": s["slug"]}, {"$set": s}, upsert=True)
                    restored_srv += 1
        if "part1_scanned_raw_vault.json" in names:
            for doc in json.loads(zf.read("part1_scanned_raw_vault.json").decode("utf-8")):
                if doc.get("_id"):
                    doc.pop("txt_tree", None)
                    doc.pop("txt_flat", None)
                    await scanned_col.replace_one({"_id": doc["_id"]}, doc, upsert=True)
                    restored_p1 += 1
        if "part2_uploaded_channel_vault.json" in names:
            for doc in json.loads(zf.read("part2_uploaded_channel_vault.json").decode("utf-8")):
                if doc.get("_id"):
                    await uploaded_col.replace_one({"_id": doc["_id"]}, doc, upsert=True)
                    restored_p2 += 1
    await bump_mini_version()
    return {"restored_part1": restored_p1, "restored_part2": restored_p2, "restored_servers": restored_srv}
