#!/usr/bin/env python3
# coding: utf-8
"""按文稿关键词抓取最新新闻配图，写入视频叠图素材（materials.json）。

图源：Bing 图片搜索（cn.bing.com 国内直连，优先近 7 天高清宽屏新闻图，每词命中 1 张最相关合格图）。
支持按 SRT 字幕内容匹配图片出现时间（展示时长默认 12 秒，画面居中）；
未找到字幕时自动回退为全片均匀分布。

用法：
  python3 mk_video/photo_materials.py --article '2.sunrich/0547_xxx.md' --video-duration 798.8
"""
import argparse, hashlib, html, io, json, re, sys, time
import urllib.parse, urllib.request
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
FRAME_W = 1280
FRAME_H = 720
IMAGE_FETCH_TIMEOUT = 8
BING_QUERY_INTERVAL = 0.5
BING_RECENT_MINUTES = 10080  # 7 天
DEFAULT_DISPLAY_SECONDS = 12.0
MIN_START_SECONDS = 8.0  # 避开片头 5 秒标题大字

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXY_OPENER = urllib.request.build_opener()
_NEWS_DOMAINS = (
    "sina.com.cn", "sohu.com", "163.com", "qq.com", "ifeng.com", "people.com.cn",
    "xinhuanet.com", "thepaper.cn", "cctv.com", "chinanews.com", "youth.cn",
    "cnr.cn", "chinadaily.com.cn", "huanqiu.com", "stcn.com", "yicai.com",
    "chnfund.com", "nbd.com.cn", "cls.cn", "eastmoney.com", "caixin.com",
    "wallstreetcn.com", "36kr.com", "reuters.com", "cnbc.com", "bloomberg.com",
)
_LOW_QUALITY_DOMAINS = (
    "zhihu.com", "weibo.com", "douban.com", "xiaohongshu.com", "baijiahao",
)

_TITLE_STOPWORDS = {
    "图片", "高清", "素材", "新闻", "视觉", "中国", "图库", "下载", "原图",
    "摄影", "照片", "现场", "资料", "视频", "封面", "壁纸", "背景", "免费",
    "最新", "今日", "热点", "专题", "报道", "记者", "来源", "百度", "搜狐",
    "网易", "腾讯", "新浪", "凤凰", "头条", "官方", "如何", "什么", "为什么",
}
_QUERY_SUFFIXES = ("局", "厅", "委", "部", "网", "报", "图", "照", "片", "率", "税", "案", "员")


def fetch(url, timeout=15, referer=None, *, direct=True):
    headers = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    opener = _DIRECT_OPENER if direct else _PROXY_OPENER
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def article_queries(md_text, limit=6):
    topics = [t.strip().lstrip("#") for t in re.findall(r"^-\s*#(\S+)", md_text, re.M)]
    queries = [t for t in topics if 2 <= len(t) <= 10]
    title = re.search(r"^#\s+(.+)", md_text, re.M)
    if title:
        core = re.split(r"[，。！？、,.!?]", title.group(1))[0].strip()
        if 4 <= len(core) <= 14:
            queries.append(core)
    seen, out = set(), []
    for q in queries:
        if q not in seen:
            seen.add(q)
            out.append(q)
    return out[:limit]


def bing_images(query, limit=15, *, recent_only=True):
    """Bing 图片搜索（cn.bing.com 国内直连），返回按相关性与新闻源排序的候选列表。"""
    qft = "+filterui:imagesize-large+filterui:aspect-wide"
    if recent_only:
        qft += f"+filterui:age-lt{BING_RECENT_MINUTES}"
    url = (
        f"https://cn.bing.com/images/async?q={urllib.parse.quote(query)}"
        f"&first=0&count={limit}&qft={urllib.parse.quote(qft)}"
    )
    try:
        page = fetch(url, timeout=15, referer="https://cn.bing.com/images/", direct=True).decode(
            "utf-8", "replace"
        )
    except Exception:
        return []

    out, seen = [], set()
    for idx, raw in enumerate(re.findall(r'm="(\{[^"]+\})"', page)):
        try:
            meta = json.loads(html.unescape(raw))
        except Exception:
            continue
        img = (meta.get("murl") or "").strip()
        if not img.startswith("http") or img in seen:
            continue
        seen.add(img)
        link = (meta.get("purl") or "").strip()
        site = urllib.parse.urlparse(link).netloc.lower()
        out.append({
            "img": img,
            "title": (meta.get("t") or "")[:80],
            "link": link,
            "site": site,
            "rank": idx,
        })

    # 保持 Bing 相关性排序为主，优先正规新闻媒体，降权低质/社区站点
    def sort_key(x):
        s = x["site"]
        tier = 0 if any(n in s for n in _NEWS_DOMAINS) else (2 if any(b in s for b in _LOW_QUALITY_DOMAINS) else 1)
        return (tier, x["rank"])

    out.sort(key=sort_key)
    return out


def valid_image(data):
    from PIL import Image, ImageStat
    try:
        im = Image.open(io.BytesIO(data))
        w, h = im.size
    except Exception:
        return None
    if w < 640 or h < 360:
        return None
    if not (1.15 <= w / h <= 2.35):
        return None
    if len(data) < 40000 or len(data) > 12 * 1024 * 1024:
        return None
    stat = ImageStat.Stat(im.convert("L"))
    if stat.stddev[0] < 34 or stat.mean[0] > 232 or stat.mean[0] < 26:
        return None
    try:
        import cv2, numpy as np
        arr = np.array(im.convert("RGB"))[:, :, ::-1].copy()
        if cv2.QRCodeDetector().detect(arr)[0]:
            return None
    except Exception:
        pass
    return w, h, im.format


def _srt_ts_to_sec(ts: str) -> float:
    h, m, rest = ts.strip().split(":")
    s, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(srt_path: Path):
    """解析 SRT 文件，返回 [(start_sec, end_sec, text), ...]。"""
    text = Path(srt_path).read_text(encoding="utf-8", errors="ignore")
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    entries = []
    ts_pat = re.compile(
        r"(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})"
    )
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        ts_idx = None
        m = None
        for idx, ln in enumerate(lines[:2]):
            m = ts_pat.search(ln)
            if m:
                ts_idx = idx
                break
        if ts_idx is None or m is None:
            continue
        cue_text = " ".join(lines[ts_idx + 1 :]).strip()
        if not cue_text:
            continue
        entries.append((_srt_ts_to_sec(m.group(1)), _srt_ts_to_sec(m.group(2)), cue_text))
    return entries


def find_matching_srt(article_path: Path, explicit_srt: str = "", mk_video_dir: Path | None = None):
    """定位与当前文稿对应的 .srt 字幕文件。"""
    if explicit_srt:
        p = Path(explicit_srt)
        if p.is_file():
            return p
        return None

    search_dir = Path(mk_video_dir) if mk_video_dir else Path(__file__).resolve().parent
    if not search_dir.is_dir():
        return None

    stem = Path(article_path).stem
    exact = search_dir / f"{stem}.srt"
    if exact.is_file():
        return exact

    # 兼容标题标点被清理后的命名（如 0551_《水浒传》有多现实？.md -> 0551_水浒传有多现实.srt）
    prefix_match = re.match(r"^(\d+)_", stem)
    if prefix_match:
        prefix = prefix_match.group(1)
        matches = sorted(
            search_dir.glob(f"{prefix}_*.srt"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]

    # 回退到 mk_video/ 下最新生成的 .srt（与 build.py 选择最新音频/字幕一致）
    all_srts = sorted(
        search_dir.glob("*.srt"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return all_srts[0] if all_srts else None


def _extract_match_terms(query: str, title: str = ""):
    """从检索词和图片标题提取带权重的字幕匹配词 [(term, weight), ...]。"""
    weights = {}

    def add_term(term: str, weight: float):
        t = term.strip()
        if len(t) < 2:
            return
        if t in _TITLE_STOPWORDS:
            return
        if weight > weights.get(t, 0.0):
            weights[t] = weight

    q_clean = re.sub(r"[#《》【】\[\]（）()\"'“”‘’，。！？、,.!?\s]+", " ", query or "").strip()
    if q_clean:
        compact_q = q_clean.replace(" ", "")
        add_term(compact_q, 10.0)
        # 去掉常见机构/后缀字得到核心词（例如 “税务局” -> “税务”）
        if len(compact_q) >= 3 and compact_q[-1] in _QUERY_SUFFIXES:
            add_term(compact_q[:-1], 6.0)
        for seg in q_clean.split():
            add_term(seg, 8.0)
            if len(seg) >= 3 and seg[-1] in _QUERY_SUFFIXES:
                add_term(seg[:-1], 5.0)
            # 长中文词切出 2 字片段，增强对口播变体的命中（如 “国考税务岗位” -> “国考”、“税务”、“岗位”）
            if len(seg) >= 4 and re.fullmatch(r"[\u4e00-\u9fff]+", seg):
                for i in range(0, len(seg) - 1):
                    add_term(seg[i : i + 2], 3.0)

    if title:
        for seg in re.findall(r"[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z0-9]{2,}", title):
            add_term(seg, 1.0)

    return list(weights.items())


def _score_cue(cue_text: str, terms):
    lowered = cue_text.lower()
    score = 0.0
    for term, weight in terms:
        if term.lower() in lowered:
            score += weight
    return score


def plan_material_timings(
    materials,
    duration: float,
    srt_entries=None,
    display_duration: float = DEFAULT_DISPLAY_SECONDS,
):
    """为素材规划出现时间：优先按字幕关键词位置匹配，展示时长保持不变，画面居中。"""
    count = len(materials)
    if count == 0:
        return []

    dur = float(duration)
    if srt_entries and dur <= 0:
        dur = srt_entries[-1][1]
    start0 = 12.0
    even_gap = max(display_duration + 2.0, (dur - 24.0) / max(1, count))
    base_duration = min(display_duration, round(even_gap - 2.0, 2))
    max_start = max(MIN_START_SECONDS, dur - base_duration - 2.0)

    valid_cues = [
        (s, e, txt)
        for (s, e, txt) in (srt_entries or [])
        if MIN_START_SECONDS <= s <= max_start
    ]

    chosen_starts = []
    planned = []

    if not valid_cues:
        for i, m in enumerate(materials):
            start_sec = round(min(max_start, start0 + i * even_gap), 2)
            planned.append((m, start_sec, "", "even"))
    else:
        min_spacing = max(base_duration + 6.0, even_gap * 0.55)
        relaxed_spacing = base_duration + 2.0

        def spacing_ok(t: float, gap_limit: float) -> bool:
            return all(abs(t - prev) >= gap_limit for prev in chosen_starts)

        for i, m in enumerate(materials):
            anchor = min(max_start, start0 + i * even_gap)
            terms = _extract_match_terms(m.get("query", ""), m.get("title", ""))
            scored = []
            for cue_start, _cue_end, cue_text in valid_cues:
                sc = _score_cue(cue_text, terms)
                if sc > 0:
                    scored.append((sc, cue_start, cue_text))

            picked = None
            mode = "srt_keyword"
            for gap_limit in (min_spacing, relaxed_spacing):
                eligible = [c for c in scored if spacing_ok(c[1], gap_limit)]
                if eligible:
                    # 优先选得分最高；同分时选最贴近当前分段锚点的字幕，兼顾语义匹配与全片分布
                    eligible.sort(
                        key=lambda c: (c[0], -abs(c[1] - anchor) / max(dur, 1.0)),
                        reverse=True,
                    )
                    picked = (eligible[0][1], eligible[0][2])
                    break

            if picked is None:
                mode = "srt_anchor"
                for gap_limit in (min_spacing, relaxed_spacing, 0.0):
                    eligible = [
                        (s, txt) for (s, _e, txt) in valid_cues if spacing_ok(s, gap_limit)
                    ]
                    if eligible:
                        eligible.sort(key=lambda c: abs(c[0] - anchor))
                        picked = eligible[0]
                        break

            start_sec = round(picked[0], 2)
            matched_sub = picked[1]
            chosen_starts.append(start_sec)
            planned.append((m, start_sec, matched_sub, mode))

    planned.sort(key=lambda x: x[1])

    items = []
    for idx, (m, start_sec, matched_sub, mode) in enumerate(planned):
        item_dur = base_duration
        if idx + 1 < len(planned):
            next_start = planned[idx + 1][1]
            if start_sec + item_dur > next_start:
                item_dur = round(max(1.0, next_start - start_sec), 2)
        item = {
            "file": m["file"],
            "start_seconds": start_sec,
            "duration_seconds": item_dur,
            "fit": "cover",
            "position": "center",
            "source_query": m["query"],
            "source_url": m["source_url"],
            "match_mode": mode,
        }
        if matched_sub:
            item["matched_subtitle"] = matched_sub[:80]
        items.append(item)
    return items


def _download_and_validate(cand: dict):
    """下载单张候选图并做尺寸/纯色/二维码质检（先直连，失败时回退系统代理）。"""
    iu = cand["img"]
    referer = cand.get("link") or "https://cn.bing.com/"
    data = None
    for direct in (True, False):
        try:
            data = fetch(iu, timeout=IMAGE_FETCH_TIMEOUT, referer=referer, direct=direct)
            if data:
                break
        except Exception:
            continue
    if not data:
        return None
    info = valid_image(data)
    if not info:
        return None
    return cand, data, info


def main():
    ap = argparse.ArgumentParser(description="按文稿关键词抓取 Bing 最新新闻配图素材")
    ap.add_argument("--article", required=True)
    ap.add_argument("--output-dir", default="mk_video/images")
    ap.add_argument("--srt", default="", help="SRT 字幕文件路径（留空则自动匹配 mk_video/*.srt）")
    ap.add_argument("--video-duration", type=float, default=0.0)
    ap.add_argument("--display-duration", type=float, default=DEFAULT_DISPLAY_SECONDS, help="单张图片展示时长（秒）")
    ap.add_argument("--max-materials", type=int, default=5)
    ap.add_argument("--queries", default="", help="自定义检索词，逗号分隔")
    ap.add_argument("--clean", action="store_true")
    args = ap.parse_args()

    md = Path(args.article).read_text(encoding="utf-8")
    outdir = Path(args.output_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    if args.clean:
        for p in outdir.iterdir():
            if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                p.unlink()

    queries = [q.strip() for q in args.queries.split(",") if q.strip()] or article_queries(md)
    print("🔎 Bing 检索词:", " / ".join(queries))

    materials, hashes = [], set()
    # 每个检索词命中最相关、合格的 1 条新闻图即可；仅当只传了 1 个词时按 max_materials 选取
    per_query_cap = 1 if len(queries) > 1 else args.max_materials

    def pick_from_candidates(q: str, cands: list, cap: int) -> int:
        taken = 0
        for cand in cands:
            if taken >= cap or len(materials) >= args.max_materials:
                break
            item = _download_and_validate(cand)
            if item is None:
                continue
            cand, data, info = item
            digest = hashlib.md5(data).hexdigest()
            if digest in hashes:
                continue
            hashes.add(digest)
            ext = "png" if "png" in (info[2] or "").lower() else "jpg"
            name = f"pic_{len(materials) + 1:02d}_{digest[:8]}.{ext}"
            (outdir / name).write_bytes(data)
            materials.append({
                "file": name,
                "query": q,
                "source_url": cand["img"],
                "source_page": cand.get("link", ""),
                "title": cand.get("title", ""),
                "width": info[0],
                "height": info[1],
                "bytes": len(data),
            })
            site = cand.get("site") or "bing"
            print(f"   ✅ {name} {info[0]}x{info[1]} {len(data)//1024}KB [{site}] {cand.get('title','')[:36]}")
            taken += 1
        return taken

    for i, q in enumerate(queries):
        if len(materials) >= args.max_materials:
            break
        if i:
            time.sleep(BING_QUERY_INTERVAL)
        # 优先近 7 天大图宽屏新闻图；若该词近 7 天无合格图，放宽为不限时间大图宽屏
        cands = bing_images(q, recent_only=True)
        print(f"  「{q}」Bing 近7天候选 {len(cands)} 条")
        taken = pick_from_candidates(q, cands, per_query_cap)
        if taken < per_query_cap and len(materials) < args.max_materials:
            fallback_cands = bing_images(q, recent_only=False)
            print(f"  「{q}」放宽时效候选 {len(fallback_cands)} 条")
            pick_from_candidates(q, fallback_cands, per_query_cap - taken)

    if not materials:
        print("❌ 未获取到可用图片")
        return 1

    srt_path = find_matching_srt(Path(args.article), explicit_srt=args.srt)
    srt_entries = parse_srt(srt_path) if srt_path else []
    if srt_path and srt_entries:
        print(f"📝 按字幕匹配图片时间点: {srt_path}（{len(srt_entries)} 条字幕）")
    else:
        print("ℹ️ 未找到可用 SRT 字幕，回退为全片均匀排布")

    dur = args.video_duration
    if dur <= 0:
        dur = srt_entries[-1][1] if srt_entries else 600.0

    items = plan_material_timings(
        materials,
        duration=dur,
        srt_entries=srt_entries,
        display_duration=args.display_duration,
    )
    for it in items:
        mm, ss = divmod(int(it["start_seconds"]), 60)
        sub_preview = it.get("matched_subtitle", "")
        print(
            f"   🕒 {mm:02d}:{ss:02d} (+{it['duration_seconds']:.0f}s) "
            f"{it['file']} [{it['match_mode']}] {sub_preview}"
        )

    manifest = {
        "article": args.article,
        "srt": str(srt_path) if srt_path else "",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "video_duration": round(dur, 3),
        "source": "bing",
        "materials": items,
    }
    (outdir / "materials.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✅ 完成：{len(items)} 张素材 → {outdir}/materials.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
