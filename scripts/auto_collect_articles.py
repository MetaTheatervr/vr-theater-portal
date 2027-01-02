#!/usr/bin/env python3
"""
VR THEATER PORTAL - 自動記事収集・取材裏取り・教科書調AI下書き生成パイプライン (v3)
- 1次情報の本文抽出（note / ブログ / YouTube）
- Gemini Google検索グラウンディングによる背景取材・裏取りリサーチ
- 丁寧で読み応えのある教科書・解説記事スタイル（1,600〜2,600文字目安）で下書きを自動生成
- 個別記事モード (individual) / 週次まとめモード (roundup) / 両方モード (both)
※ 外部パッケージ不要（Python 3標準ライブラリのみ）
"""

import argparse
import datetime
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

JST = datetime.timezone(datetime.timedelta(hours=9))
USER_AGENT = "VRTheaterPortalBot/1.1 (+https://metatheatervr.github.io/)"
VALID_CATEGORIES = {"VIDEO", "FEATURE", "INTERVIEW", "REPORT", "NEWS", "GUIDE"}

EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\U0000FE0F"
    "\u25B6\u25B7\u25C0\u25C1\u275A\u2713\u2714\u2715\u2716\u2605\u2606\u2665\u2661"
    "\U0001D54F"
    "]+"
)


def strip_emojis(text: str) -> str:
    return EMOJI_RE.sub("", str(text or "")).strip()


def _norm_compare(s: str) -> str:
    s = re.sub(r"^#+\s*", "", str(s or "").lower())
    s = s.replace("**", "")
    return re.sub(r"[\s　「」『』【】（）()\[\]〈〉《》｜|・:：!！?？,、.。〜～\-—_/]", "", s)


def calc_text_similarity(a: str, b: str) -> float:
    s1 = _norm_compare(a)
    s2 = _norm_compare(b)
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0
    min_len = min(len(s1), len(s2))
    max_len = max(len(s1), len(s2))
    if min_len >= 8 and (s1 in s2 or s2 in s1):
        return max(0.76, min_len / max_len)
    if len(s1) < 2 or len(s2) < 2:
        return 0.0
    bg1: dict[str, int] = {}
    for i in range(len(s1) - 1):
        g = s1[i : i + 2]
        bg1[g] = bg1.get(g, 0) + 1
    inter = 0
    for i in range(len(s2) - 1):
        g = s2[i : i + 2]
        c = bg1.get(g, 0)
        if c > 0:
            inter += 1
            bg1[g] = c - 1
    return (2.0 * inter) / ((len(s1) - 1) + (len(s2) - 1))


def optimize_title_text(raw_title: str) -> str:
    t = strip_emojis(raw_title)
    t = re.sub(r"^#+\s*", "", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t).replace("**", "")
    t = re.sub(r"\s*[｜|\-]\s*(?:note（ノート）|note|YouTube|VR THEATER PORTAL|VR THEATER MAGAZINE)\s*$", "", t, flags=re.I)
    t = re.sub(r"\s{2,}", " ", t).strip()
    m = re.match(r"^(.{6,}?)\s*[：:|｜\-—]\s*(.{6,})$", t)
    if m and calc_text_similarity(m.group(1), m.group(2)) >= 0.8:
        t = m.group(1).strip() if len(m.group(1)) >= len(m.group(2)) else m.group(2).strip()
    return t[:100]


def ensure_unique_title(candidate_title: str, existing_titles: list[str], fallback_tag: str = "") -> str:
    clean = optimize_title_text(candidate_title)
    if not any(calc_text_similarity(clean, ex) >= 0.82 for ex in existing_titles):
        return clean
    if fallback_tag and fallback_tag not in clean:
        tagged = f"{clean}（{fallback_tag}）"[:100]
        if not any(_norm_compare(tagged) == _norm_compare(ex) for ex in existing_titles):
            return tagged
    for idx in range(2, 10):
        numbered = f"{clean}（続報{idx}）"[:100]
        if not any(_norm_compare(numbered) == _norm_compare(ex) for ex in existing_titles):
            return numbered
    return clean


def normalize_portal_markdown(text: str, title: str = "", excerpt: str = "") -> str:
    """記事タイトル・リード文の重複除去、見出し階層（## / ###）・箇条書き・リンク書式の自動最適化"""
    s = strip_emojis(text)
    clean_title = optimize_title_text(title)
    norm_title = _norm_compare(clean_title)
    norm_excerpt = _norm_compare(excerpt)

    cleaned: list[str] = []
    content_para_count = 0
    last_heading_norm = ""
    seen_footnote = False
    seen_major_headings: list[str] = []

    for raw_line in s.splitlines():
        line = raw_line.strip()
        if not line:
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue

        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", line):
            cleaned.append("---")
            continue

        hm = re.match(r"^(#{1,6})\s*(?:##+\s*)?(.+)$", line)
        if hm:
            level = len(hm.group(1))
            htext = re.sub(r"\*\*(.+?)\*\*", r"\1", hm.group(2)).replace("**", "")
            htext = re.sub(r"[：:]\s*$", "", htext).strip()
            norm_h = _norm_compare(htext)
            if not norm_h:
                continue
            # 序盤（最初の1段落以内）で記事タイトルと重複・酷似している見出し（# / ## / ### すべて）を除去
            if content_para_count <= 1 and norm_title and (
                norm_h == norm_title
                or calc_text_similarity(htext, clean_title) >= 0.64
            ):
                continue
            # 直前または記事内の既存見出しとの重複を除去
            if last_heading_norm and (norm_h == last_heading_norm or calc_text_similarity(norm_h, last_heading_norm) >= 0.85):
                continue
            if level <= 2 and any(prev == norm_h or (len(norm_h) >= 8 and calc_text_similarity(norm_h, prev) >= 0.88) for prev in seen_major_headings):
                continue
            # 末尾の「掲載情報」セクション重複を防止
            if re.match(r"^(?:掲載情報|本記事の掲載情報)", htext):
                if seen_footnote:
                    break
                seen_footnote = True

            last_heading_norm = norm_h
            if level <= 2:
                seen_major_headings.append(norm_h)
            prefix = "### " if level >= 3 else "## "
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            cleaned.append(prefix + htext)
            continue

        if content_para_count == 0:
            stripped_line = re.sub(r"^\*\*(.+)\*\*$", r"\1", line)
            stripped_line = re.sub(r"^title\s*[:：]\s*", "", stripped_line, flags=re.I).strip()
            norm_line = _norm_compare(stripped_line)
            if norm_title and (norm_line == norm_title or (len(stripped_line) <= 120 and calc_text_similarity(stripped_line, clean_title) >= 0.68)):
                continue
            if norm_excerpt and len(norm_excerpt) >= 18 and (norm_line == norm_excerpt or calc_text_similarity(stripped_line, excerpt) >= 0.75):
                continue

        # 箇条書き記号の統一（* / ・ / • -> - ）
        if re.match(r"^(?:\*|・|•)\s+", line):
            line = "- " + re.sub(r"^(?:\*|・|•)\s+", "", line)
        elif re.match(r"^・(?=[^\s・])", line) and len(line) <= 140:
            line = "- " + line[1:].strip()

        # 閉じ忘れの ** を補正
        if line.count("**") % 2 == 1:
            line = line.replace("**", "")

        content_para_count += 1
        last_heading_norm = ""
        cleaned.append(line)

    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return "\n".join(cleaned).strip()


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    s = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.S | re.I)
    s = re.sub(r"<style\b[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<noscript\b[^>]*>.*?</noscript>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<(?:header|footer|nav|aside)\b[^>]*>.*?</(?:header|footer|nav|aside)>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(?:p|div|li|h[1-6]|section|article|blockquote)\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def http_get_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "ja,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def http_json(url: str, method: str = "GET", headers: dict | None = None, payload: dict | None = None, timeout: int = 90):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} {url}: {err_body[:400]}") from e


def parse_dt(raw: str) -> datetime.datetime:
    if not raw:
        return datetime.datetime.now(JST)
    s = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(JST)
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(JST)
    except Exception:
        return datetime.datetime.now(JST)


def detect_source_service(url: str, default_label: str = "Web") -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower().replace("www.", "")
        if "note.com" in host:
            return "note"
        if "youtube.com" in host or "youtu.be" in host:
            return "YouTube"
        if "hatenablog" in host or "hatenadiary" in host:
            return "はてなブログ"
        if "cluster.mu" in host:
            return "cluster"
        if "prtimes.jp" in host:
            return "PR TIMES"
        if "news.google.com" in host:
            return default_label
        return host or default_label
    except Exception:
        return default_label


def is_youtube_url(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(url).netloc.lower().replace("www.", "").replace("m.", "")
        return host in ("youtube.com", "youtu.be", "youtube-nocookie.com")
    except Exception:
        return False


def extract_youtube_id(url: str) -> str:
    if not url:
        return ""
    m_thumb = re.search(r"(?:ytimg\.com|img\.youtube\.com)/vi(?:_webp)?/([a-zA-Z0-9_-]{11})/", url, flags=re.I)
    if m_thumb:
        return m_thumb.group(1)
    try:
        u = urllib.parse.urlparse(url)
        host = u.netloc.lower().replace("www.", "").replace("m.", "")
        vid = ""
        if host == "youtu.be":
            vid = u.path.strip("/").split("/")[0]
        elif host in ("youtube.com", "youtube-nocookie.com"):
            if u.path == "/watch":
                qs = urllib.parse.parse_qs(u.query)
                vid = (qs.get("v") or [""])[0]
            else:
                m = re.match(r"^/(?:live|embed|shorts|v)/([a-zA-Z0-9_-]{11})", u.path)
                if m:
                    vid = m.group(1)
        return vid if re.match(r"^[a-zA-Z0-9_-]{11}$", vid) else ""
    except Exception:
        return "" 


def fetch_page_details(url: str) -> dict:
    """元ページから OGP画像・説明文・本文テキスト（最大4,000文字）を取得して取材素材にする"""
    if not url or "news.google.com" in url:
        return {}
    try:
        raw_html = http_get_text(url, timeout=15)[:350000]
    except Exception:
        return {}

    def find_meta(prop_or_name: str) -> str:
        patterns = [
            rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop_or_name)}["\'][^>]+content=["\']([^"\']+)["\']',
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop_or_name)}["\']',
        ]
        for pat in patterns:
            m = re.search(pat, raw_html, flags=re.I)
            if m:
                return html.unescape(m.group(1)).strip()
        return ""

    image = find_meta("og:image") or find_meta("twitter:image")
    if image and not image.startswith("https://"):
        image = ""
    desc = find_meta("og:description") or find_meta("description")

    # 1. JSON-LD に articleBody があれば最優先で抽出
    body_text = ""
    for ld_match in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', raw_html, flags=re.S | re.I):
        try:
            ld_data = json.loads(ld_match.group(1).strip())
            nodes = ld_data if isinstance(ld_data, list) else [ld_data]
            for node in nodes:
                if isinstance(node, dict) and isinstance(node.get("articleBody"), str) and len(node["articleBody"]) > len(body_text):
                    body_text = clean_html_text(node["articleBody"])
        except Exception:
            pass

    # 2. <article> または <main> 領域から本文抽出
    if len(body_text) < 300:
        for tag_pat in (r"<article\b[^>]*>(.*?)</article>", r"<main\b[^>]*>(.*?)</main>"):
            m = re.search(tag_pat, raw_html, flags=re.S | re.I)
            if m:
                candidate = clean_html_text(m.group(1))
                if len(candidate) > len(body_text):
                    body_text = candidate

    # 3. それでも短ければ <body> 全体からノイズ除去して抽出
    if len(body_text) < 250:
        m = re.search(r"<body\b[^>]*>(.*?)</body>", raw_html, flags=re.S | re.I)
        if m:
            candidate = clean_html_text(m.group(1))
            if len(candidate) > len(body_text):
                body_text = candidate

    return {
        "image": image,
        "description": desc,
        "full_text": body_text[:4000],
    }


def parse_feed(xml_text: str, source_service: str, is_video_feed: bool = False) -> list[dict]:
    """RSS 2.0 と Atom フィードの両方を統一形式で解析"""
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        print(f"[WARN] XML parse error ({source_service}): {e}")
        return items

    def local_tag(el) -> str:
        return el.tag.split("}", 1)[-1] if "}" in el.tag else el.tag

    # Atom (<entry>)
    entries = [el for el in root.iter() if local_tag(el) == "entry"]
    if entries:
        for entry in entries:
            title, link, published, summary, author, thumb = "", "", "", "", "", ""
            for child in entry:
                t = local_tag(child)
                if t == "title" and child.text:
                    title = child.text.strip()
                elif t == "link":
                    href = child.attrib.get("href", "")
                    if href and (not link or child.attrib.get("rel", "alternate") == "alternate"):
                        link = href.strip()
                elif t in ("published", "updated") and child.text and not published:
                    published = child.text.strip()
                elif t in ("summary", "content") and child.text and not summary:
                    summary = clean_html_text(child.text)
                elif t == "author":
                    for sub in child:
                        if local_tag(sub) == "name" and sub.text:
                            author = sub.text.strip()
                elif t == "group":
                    for sub in child:
                        st = local_tag(sub)
                        if st == "description" and sub.text and not summary:
                            summary = clean_html_text(sub.text)
                        elif st == "thumbnail" and sub.attrib.get("url") and not thumb:
                            thumb = sub.attrib["url"].strip()
            if title and link:
                items.append({
                    "title": title,
                    "url": link,
                    "published_at": parse_dt(published),
                    "summary": summary[:1500],
                    "author": author,
                    "thumbnail": thumb if thumb.startswith("https://") else "",
                    "source_service": source_service,
                    "is_video": is_video_feed or is_youtube_url(link),
                })
        return items

    # RSS 2.0 (<item>)
    rss_items = [el for el in root.iter() if local_tag(el) == "item"]
    for item in rss_items:
        title, link, pub_date, desc, author, thumb = "", "", "", "", "", ""
        for child in item:
            t = local_tag(child)
            if t == "title" and child.text:
                title = child.text.strip()
            elif t == "link" and child.text:
                link = child.text.strip()
            elif t in ("pubDate", "date") and child.text and not pub_date:
                pub_date = child.text.strip()
            elif t in ("description", "encoded") and child.text:
                cleaned = clean_html_text(child.text)
                if len(cleaned) > len(desc):
                    desc = cleaned
            elif t in ("creatorName", "creator", "author") and child.text and not author:
                author = child.text.strip()
            elif t == "thumbnail" and child.attrib.get("url") and not thumb:
                thumb = child.attrib["url"].strip()
            elif t == "enclosure" and child.attrib.get("url") and not thumb:
                if "image" in child.attrib.get("type", ""):
                    thumb = child.attrib["url"].strip()
            elif t == "thumbnail" and child.text and not thumb:
                thumb = child.text.strip()

        if title and link:
            items.append({
                "title": title,
                "url": link,
                "published_at": parse_dt(pub_date),
                "summary": desc[:1500],
                "author": author,
                "thumbnail": thumb if thumb.startswith("https://") else "",
                "source_service": detect_source_service(link, source_service),
                "is_video": is_video_feed or is_youtube_url(link),
            })
    return items


def collect_candidates(cfg: dict, lookback_days: int) -> list[dict]:
    cutoff = datetime.datetime.now(JST) - datetime.timedelta(days=lookback_days)
    exclude_kws = [k.lower() for k in cfg.get("exclude_keywords", []) if k]
    all_items: list[dict] = []

    # 1. note タグ RSS
    for tag in cfg.get("note_hashtags", []):
        rss_url = f"https://note.com/hashtag/{urllib.parse.quote(tag)}/rss"
        try:
            xml_text = http_get_text(rss_url)
            parsed = parse_feed(xml_text, "note", is_video_feed=False)
            print(f"[INFO] note #{tag}: {len(parsed)} items")
            all_items.extend(parsed)
        except Exception as e:
            print(f"[WARN] Failed note RSS #{tag}: {e}")

    # 2. YouTube チャンネル RSS
    for cid in cfg.get("youtube_channel_ids", []):
        cid = str(cid).strip()
        if not cid:
            continue
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={urllib.parse.quote(cid)}"
        try:
            xml_text = http_get_text(rss_url)
            parsed = parse_feed(xml_text, "YouTube", is_video_feed=True)
            print(f"[INFO] YouTube {cid}: {len(parsed)} items")
            all_items.extend(parsed)
        except Exception as e:
            print(f"[WARN] Failed YouTube RSS {cid}: {e}")

    # 3. 追加 RSS（Googleニュース・劇団ブログ等）
    for feed in cfg.get("extra_rss_feeds", []):
        f_url = str(feed.get("url", "")).strip()
        f_name = str(feed.get("source_service") or feed.get("name") or "Web").strip()
        if not f_url:
            continue
        try:
            xml_text = http_get_text(f_url)
            parsed = parse_feed(xml_text, f_name, is_video_feed=False)
            print(f"[INFO] Extra RSS {f_name}: {len(parsed)} items")
            all_items.extend(parsed)
        except Exception as e:
            print(f"[WARN] Failed extra RSS {f_name}: {e}")

    # 期間・重複URL・除外ワードで整理
    dedup = {}
    for it in all_items:
        if it["published_at"] < cutoff:
            continue
        haystack = (it["title"] + " " + it["summary"]).lower()
        if any(kw in haystack for kw in exclude_kws):
            continue
        norm_url = it["url"].split("#")[0].rstrip("/")
        if norm_url in dedup:
            continue
        if any(calc_text_similarity(it["title"], prev["title"]) >= 0.80 for prev in dedup.values()):
            continue
        dedup[norm_url] = it

    result = sorted(dedup.values(), key=lambda x: x["published_at"], reverse=True)
    print(f"[INFO] Total recent unique candidates ({lookback_days}d): {len(result)}")
    return result


# =========================================================================
# Supabase REST API ヘルパー
# =========================================================================
class SupabaseAdmin:
    def __init__(self, url: str, service_key: str):
        self.base = url.rstrip("/")
        self.headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
        }

    def get_existing_articles_meta(self) -> tuple[set[str], list[str], list[dict]]:
        endpoint = f"{self.base}/rest/v1/articles?select=id,external_url,video_url,cover_url,title&order=published_at.desc&limit=500"
        _, rows = http_json(endpoint, headers=self.headers)
        urls: set[str] = set()
        titles: list[str] = []
        row_list: list[dict] = list(rows or [])
        for r in row_list:
            for k in ("external_url", "video_url"):
                val = (r.get(k) or "").strip().split("#")[0].rstrip("/")
                if val:
                    urls.add(val)
            t = (r.get("title") or "").strip()
            if t:
                titles.append(t)
        return urls, titles, row_list

    def update_article_cover(self, article_id: str, new_cover_url: str) -> None:
        endpoint = f"{self.base}/rest/v1/articles?id=eq.{urllib.parse.quote(article_id)}"
        hdrs = dict(self.headers)
        hdrs["Prefer"] = "return=minimal"
        http_json(endpoint, method="PATCH", headers=hdrs, payload={"cover_url": new_cover_url})

    def get_default_author_id(self) -> str | None:
        env_id = os.environ.get("ARTICLE_AUTHOR_ID", "").strip()
        if env_id:
            return env_id
        endpoint = f"{self.base}/rest/v1/profiles?is_admin=eq.true&select=id&limit=1"
        try:
            _, rows = http_json(endpoint, headers=self.headers)
            if rows and rows[0].get("id"):
                return rows[0]["id"]
        except Exception as e:
            print(f"[WARN] Could not auto-detect admin author_id: {e}")
        return None

    def insert_article(self, payload: dict) -> dict:
        endpoint = f"{self.base}/rest/v1/articles"
        hdrs = dict(self.headers)
        hdrs["Prefer"] = "return=representation"
        _, data = http_json(endpoint, method="POST", headers=hdrs, payload=payload)
        return data[0] if isinstance(data, list) and data else {}


# =========================================================================
# Gemini API ヘルパー（裏取り取材 ＋ 長文教科書調記事生成）
# =========================================================================
def parse_json_loose(raw_text: str) -> dict:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.S).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, flags=re.S)
        if m:
            return json.loads(m.group(0), strict=False)
        raise


def extract_grounding_sources(res: dict) -> list[dict]:
    """Gemini の Google検索グラウンディング結果から参照ソース一覧を抽出"""
    sources = []
    seen = set()
    cand = (res.get("candidates") or [{}])[0]
    meta = cand.get("groundingMetadata") or {}
    for chunk in meta.get("groundingChunks") or []:
        web = chunk.get("web") or {}
        title = strip_emojis(web.get("title") or "")
        uri = (web.get("uri") or "").strip()
        if not title and not uri:
            continue
        key = uri or title
        if key in seen:
            continue
        seen.add(key)
        sources.append({"title": title, "uri": uri})
    return sources[:8]


def call_gemini_json(api_key: str, model: str, system_instruction: str, user_prompt: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    body = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }
    _, res = http_json(url, method="POST", payload=body, timeout=90)
    parts = (res.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    raw_text = "".join(p.get("text", "") for p in parts).strip()
    return parse_json_loose(raw_text)


def research_topic_with_gemini(api_key: str, model: str, item: dict, source_text: str) -> tuple[str, list[dict]]:
    """個別記事の執筆前に Google検索グラウンディングで裏取り・背景取材を行う"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    today_str = datetime.datetime.now(JST).strftime("%Y年%m月%d日")
    prompt = (
        f"あなたはVR演劇専門メディアの取材・ファクトチェック担当記者です。今日の日付は {today_str} です。\n"
        f"以下の一次情報をもとに、読者へ丁寧で正確な解説記事を書くための「取材・裏取りメモ」を作成してください。\n\n"
        f"【一次情報】\n"
        f"- 媒体: {item['source_service']}\n"
        f"- 発信者: {item['author'] or '不明'}\n"
        f"- タイトル: {item['title']}\n"
        f"- URL: {item['url']}\n"
        f"- 公開日: {item['published_at'].strftime('%Y-%m-%d')}\n"
        f"- 抽出テキスト（抜粋）:\n{(source_text or item['summary'] or '')[:1800]}\n\n"
        f"【Google検索で確認・裏取りしてほしい事項】\n"
        f"1. 登場する劇団・団体・クリエイター・発信者のプロフィールや、これまでの主な活動実績（VRChat / cluster等の活動拠点を含む）。\n"
        f"2. 言及されている公演・イベント・企画の公式情報（開催日程、会場プラットフォーム、参加方式、公式サイトや関連告知の有無）。\n"
        f"3. 記事を理解する上で初心者に丁寧に解説すべきVR演劇特有の用語・技術・文化的背景（例：イマーシブ演劇、パーティクルライブ、アバター演技、ワールド演出、Groupインスタンス等、話題に関係するもの）。\n\n"
        f"【厳守ルール】\n"
        f"- 検索で裏取りできた事実と、確認できなかった事項を明確に分けてメモすること。\n"
        f"- 確認できない日時・料金・キャスト名・裏話は絶対に推測しないこと。\n"
        f"- 絵文字は使わず、日本語で800〜1,200文字程度の取材メモにまとめること。"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 4096,
        },
    }
    try:
        _, res = http_json(url, method="POST", payload=body, timeout=90)
        parts = (res.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        memo = strip_emojis("".join(p.get("text", "") for p in parts))
        sources = extract_grounding_sources(res)
        print(f"[INFO] Research memo gathered ({len(memo)} chars, {len(sources)} sources) for: {item['title'][:40]}")
        return memo, sources
    except Exception as e:
        print(f"[WARN] Background research skipped for {item['url']}: {e}")
        return "", []


def call_gemini_web_search(api_key: str, model: str, queries: list[str]) -> str:
    """週次まとめ用に Google検索グラウンディングで直近1週間のVR演劇の話題を深掘り取材"""
    if not queries:
        return ""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    today_str = datetime.datetime.now(JST).strftime("%Y年%m月%d日")
    prompt = (
        f"あなたはVR演劇専門メディアの取材記者です。今日の日付は {today_str} です。\n"
        f"以下の検索テーマに関連する、直近1週間以内のVR演劇・VRChat演劇・cluster演劇の公演告知・上演レポート・関連イベント・新技術や話題をGoogle検索で取材してください。\n"
        f"検索テーマ: {', '.join(queries)}\n\n"
        f"確認できた事実のみを最大5件選び、各件について以下の形式で詳しくメモしてください。\n"
        f"- 話題・公演名\n"
        f"- 劇団・主催者・発信者\n"
        f"- 確認できた公式情報（プラットフォーム、日程・概要・特徴など事実のみ）\n"
        f"- 参照URL（確認できたもののみ）\n"
        f"注意: 推測や創作は絶対に行わず、絵文字も使わないでください。"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 4096,
        },
    }
    try:
        _, res = http_json(url, method="POST", payload=body, timeout=90)
        parts = (res.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        return strip_emojis("".join(p.get("text", "") for p in parts))
    except Exception as e:
        print(f"[WARN] Gemini web search skipped: {e}")
        return ""


SYSTEM_PROMPT_INDIVIDUAL = """あなたはVR演劇の専門解説メディア「VR THEATER PORTAL」の編集者兼ライターです。
提供される「一次情報（元記事・動画の抽出テキスト）」および「事前の取材・裏取りメモ」をもとに、
読者がVR演劇への理解を深められる、**丁寧で読み応えのある教科書・専門解説記事スタイル**の記事を日本語で執筆してください。

文体と品質の基準（最重要）:
1. **教科書のように丁寧で論理的な文体**:
   - 一言の感想やSNS風の軽い紹介で終わらせず、落ち着いた「です・ます」調で筋道立てて丁寧に解説すること。
   - 読者が「そもそもこの話題は何なのか」「どのような背景・工夫があるのか」「VR演劇全体の中でどんな意味を持つのか」まで納得できる深さで肉付けすること。
2. **十分な文量と構成（本文 1,600〜2,600文字程度を目安）**:
   - 必ず以下の章立て（`## 見出し`）をベースに、各セクションを複数段落や整理された箇条書きで充実させること。
     - `## はじめに（本記事の概要）`: 取り上げる記事・配信の主題と、注目すべきポイントを丁寧に導入する。
     - `## 基礎情報と背景`: 発信者・劇団・関連企画について、一次情報と取材メモから裏取りできた事実を整理して紹介する。
     - `## 内容の詳しい解説と見どころ`: 元記事・動画で語られている要点、表現・演出・制作上の工夫、観劇者にとっての注目点を複数段落で掘り下げる。
     - `## VR演劇の視点からの補足解説`: 初めてVR演劇に触れる読者にも分かるよう、話題に関連するVR演劇特有の仕組み・用語・鑑賞文化（例：プラットフォームの特性、アバター演技、ワールド演出、観劇スタイル等）を教科書のように噛み砕いて解説する。
     - `## まとめと一次情報のご案内`: 記事全体の要点を静かに振り返り、元の記事・動画で全文・本編を確認するよう丁寧に案内する。
3. **ファクトチェックと著作権の厳守**:
   - 一次情報および取材メモに記載されていない日時・料金・キャスト名・裏話は絶対に推測・捏造しないこと（未確認の項目には無理に触れない）。
   - 元記事の文章をそのままコピーせず、自分の言葉で構造化・解説し、元の発信者への敬意と送客を徹底すること。
4. **サイト表示仕様の厳守**:
   - 絵文字・記号装飾（★・♥・▶・✨等）は一切使用しないこと。
   - 使用可能な記法は次の4種のみ:
     - 大見出し: `## 見出し名` / 小見出し: `### 小見出し名`（※ 本文冒頭に記事タイトル `# タイトル` を繰り返さないこと）
     - 箇条書き: `- 項目`
     - 強調: `**重要な語句**`
     - ポイント囲み（定義や要約の強調に活用可）: `> テキスト`
   - Markdownリンク記法 `[文字](URL)` は使用禁止（URLを書く場合はそのまま記載する）。
5. VR演劇（VRChat / cluster / メタバース演劇・イマーシブ・朗読劇・バーチャル舞台演出等）と明らかに無関係な内容だった場合は `relevant` を `false` にすること。

必ず以下のJSON形式のみを出力してください:
{
  "relevant": true,
  "category": "REPORT | VIDEO | NEWS | INTERVIEW | FEATURE | GUIDE のいずれか1つ",
  "title": "丁寧で分かりやすい解説記事タイトル（55文字以内・絵文字なし）",
  "excerpt": "記事の主題と学びが伝わるリード文（110〜150文字・絵文字なし）",
  "body": "1,600〜2,600文字程度の丁寧な教科書調の解説本文（指定の ## 見出し構成を使用）"
}"""


SYSTEM_PROMPT_ROUNDUP = """あなたはVR演劇の専門解説メディア「VR THEATER PORTAL」の編集長です。
直近1週間に収集・取材したVR演劇（VRChat / cluster / メタバース演劇）のトピック一覧とWeb取材メモをもとに、
単なるニュースの羅列ではなく、**背景や見どころまで丁寧に読み解く「週刊VR演劇レビュー（教科書調まとめ記事）」**を日本語で執筆してください。

文体と品質の基準（最重要）:
1. **丁寧で落ち着いた解説調（「です・ます」調）**:
   - 読者が今週のVR演劇シーンの流れを体系的に理解できるよう、1トピックごとに背景・要点・注目理由を丁寧に肉付けすること。
2. **十分な文量と構成（本文 2,000〜3,200文字程度を目安）**:
   - `## 今週のVR演劇シーン概況`: 直近1週間の全体的な動きや共通する傾向を丁寧に整理する。
   - 各注目トピックごとに独立した `## ` 見出しを立て（3〜5本程度厳選）、それぞれ「概要と背景」「押さえておきたいポイント（箇条書き）」「VR演劇としての注目点・補足解説」「参照元URL」を複数段落で丁寧に解説する。
   - `## 今週のまとめと観劇のヒント`: 読者に向けて今週の振り返りと、今後の観劇や情報収集に役立つ視点を教科書のように整理して結ぶ。
3. **事実確認の厳守**:
   - 提供された素材にない日時・料金・キャスト名・URLは絶対に捏造しないこと。確認できたURLのみ出典として明記すること。
4. **サイト表示仕様の厳守**:
   - 絵文字・記号装飾は一切使用しないこと。
   - 記法は `## 大見出し`、`### 小見出し`、`- 箇条書き`、`1. 番号リスト`、`**太字**`、`> 引用/ポイント` を使用し、本文冒頭に記事タイトルを繰り返さないこと。

必ず以下のJSON形式のみを出力してください:
{
  "title": "今週のVR演劇トピック解説まとめ（YYYY/MM/DD号）形式のタイトル（55文字以内）",
  "category": "NEWS",
  "excerpt": "今週の主要トピックと全体傾向を丁寧にまとめたリード文（110〜150文字）",
  "body": "2,000〜3,200文字程度の丁寧な週次解説記事本文"
}"""

FOOTNOTE_TEXT = (
    "\n\n## 掲載情報および修正のご連絡について\n"
    "本記事は公開されている一次情報および関連資料をもとに、VR演劇シーンの記録と紹介を目的として作成しています。"
    "記載内容の修正・追記・削除のご要望、または公式フライヤー画像・チケット予約枠・キャストクレジットのご登録につきましては、"
    "当サイトの主催者管理画面またはお問い合わせ窓口よりいつでもご連絡いただけます。"
)


def generate_individual_drafts(cfg: dict, sb: SupabaseAdmin | None, api_key: str, model: str, candidates: list[dict], existing_urls: set[str], existing_titles: list[str], author_id: str | None, dry_run: bool) -> list[dict]:
    created = []
    limit = int(cfg.get("max_individual_per_run", 3))
    auto_pub = bool(cfg.get("auto_publish", False))
    default_author = cfg.get("author_name_individual", "VR THEATER PORTAL")

    for item in candidates:
        if len(created) >= limit:
            break
        norm_url = item["url"].split("#")[0].rstrip("/")
        if norm_url in existing_urls:
            continue
        if any(calc_text_similarity(item["title"], ex_t) >= 0.80 for ex_t in existing_titles):
            print(f"[SKIP] Topic title already covered: {item['title']}")
            continue

        # STEP 1: 元ページから本文・OGPを深く取得
        page = fetch_page_details(item["url"])
        yt_id = extract_youtube_id(item["url"])
        if yt_id:
            og_img = page.get("image", "")
            cover_url = og_img if (og_img.startswith("https://") and "?v=" not in og_img) else f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
        else:
            cover_url = page.get("image", "") or item["thumbnail"]
        summary = item["summary"] or page.get("description", "")
        full_text = page.get("full_text", "")
        source_body = full_text if len(full_text) > len(summary) else summary

        # STEP 2: Gemini + Google検索で裏取り・背景取材を実施
        research_memo, grounding_sources = research_topic_with_gemini(api_key, model, item, source_body)
        time.sleep(1)

        sources_text = ""
        if grounding_sources:
            sources_text = "\n".join(
                f"- {s['title']} ({s['uri']})" if s["uri"] else f"- {s['title']}"
                for s in grounding_sources
            )

        user_prompt = (
            f"【一次情報の基本データ】\n"
            f"- 媒体: {item['source_service']}\n"
            f"- 動画コンテンツか: {'はい' if item['is_video'] else 'いいえ'}\n"
            f"- 発信者名: {item['author'] or '不明'}\n"
            f"- 公開日時: {item['published_at'].strftime('%Y-%m-%d %H:%M JST')}\n"
            f"- 元タイトル: {item['title']}\n"
            f"- 元URL: {item['url']}\n\n"
            f"【一次情報から抽出した本文・概要テキスト】\n"
            f"{(source_body or '（本文抽出不可。タイトルと取材メモから確認できた事実の範囲内でのみ解説してください）')[:3800]}\n\n"
            f"【事前の取材・裏取りメモ（Google検索による補足確認）】\n"
            f"{research_memo or '（追加のWeb裏取り情報は取得できませんでした。一次情報に書かれている事実と、VR演劇の一般的な基礎知識の補足のみを用いて丁寧に執筆してください）'}\n\n"
            f"【裏取り時に参照した外部ページ名】\n"
            f"{sources_text or '（なし）'}\n\n"
            f"【既存の掲載記事タイトル（これらと題字・切り口・定型フレーズが被らない固有の38文字前後の簡潔な題字にすること）】\n"
            f"{chr(10).join('- ' + t for t in existing_titles[:15]) if existing_titles else '（なし）'}\n\n"
            f"上記をもとに、1,600〜2,600文字程度の丁寧で読み応えのある教科書調の解説記事を作成してください。"
        )

        # STEP 3: 教科書調の長文解説記事を生成
        try:
            ai = call_gemini_json(api_key, model, SYSTEM_PROMPT_INDIVIDUAL, user_prompt)
        except Exception as e:
            print(f"[WARN] Gemini generation failed for {item['url']}: {e}")
            continue

        if not ai.get("relevant"):
            print(f"[SKIP] Not relevant to VR theater: {item['title']}")
            continue

        cat = str(ai.get("category", "NEWS")).upper().strip()
        if item["is_video"]:
            cat = "VIDEO"
        if cat not in VALID_CATEGORIES:
            cat = "NEWS"

        raw_ai_title = ai.get("title") or item["title"]
        title = ensure_unique_title(raw_ai_title, existing_titles, fallback_tag=item["source_service"])
        existing_titles.insert(0, title)
        excerpt = strip_emojis(ai.get("excerpt") or summary[:140])[:240]
        body = normalize_portal_markdown((ai.get("body") or "") + FOOTNOTE_TEXT, title=title, excerpt=excerpt)

        payload = {
            "title": title,
            "category": cat,
            "author_name": strip_emojis(default_author)[:60],
            "cover_url": cover_url if cover_url.startswith("https://") else "",
            "video_url": item["url"] if item["is_video"] else "",
            "external_url": None if item["is_video"] else item["url"],
            "source_service": item["source_service"],
            "excerpt": excerpt,
            "body": body,
            "related_play_id": None,
            "is_featured": False,
            "is_published": auto_pub,
            "published_at": item["published_at"].isoformat(),
        }
        if author_id:
            payload["author_id"] = author_id

        if dry_run:
            print(f"[DRY-RUN] Individual draft ({len(body)} chars): [{cat}] {title} ({item['url']})")
            created.append(payload)
        else:
            row = sb.insert_article(payload)
            existing_urls.add(norm_url)
            print(f"[OK] Saved individual draft ({len(body)} chars): [{cat}] {title} -> id={row.get('id')}")
            created.append(row or payload)

    return created


def generate_roundup_draft(cfg: dict, sb: SupabaseAdmin | None, api_key: str, model: str, candidates: list[dict], existing_titles: list[str], author_id: str | None, dry_run: bool) -> dict | None:
    now_jst = datetime.datetime.now(JST)
    date_label = now_jst.strftime("%Y/%m/%d")
    if any((date_label in ex_t and "まとめ" in ex_t) for ex_t in existing_titles):
        print(f"[SKIP] Weekly roundup for {date_label} already exists.")
        return None
    auto_pub = bool(cfg.get("auto_publish", False))
    default_author = cfg.get("author_name_roundup", "VR THEATER PORTAL")

    # 上位候補は本文抜粋も軽く補完して情報密度を上げる
    rss_lines = []
    for idx, it in enumerate(candidates[:10], 1):
        snippet = it["summary"] or ""
        if idx <= 5 and len(snippet) < 350:
            page = fetch_page_details(it["url"])
            snippet = (page.get("full_text") or page.get("description") or snippet)[:450]
        else:
            snippet = snippet[:320]
        rss_lines.append(
            f"{idx}. [{it['source_service']}] {it['title']}\n"
            f"   発信者: {it['author'] or '不明'}\n"
            f"   URL: {it['url']}\n"
            f"   日時: {it['published_at'].strftime('%Y-%m-%d')}\n"
            f"   内容抜粋: {snippet}"
        )

    web_notes = call_gemini_web_search(api_key, model, cfg.get("web_search_queries_for_roundup", []))

    if not rss_lines and not web_notes:
        print("[INFO] No topics available for weekly roundup.")
        return None

    user_prompt = (
        f"発行日: {date_label}（週刊VR演劇トピック解説まとめ）\n\n"
        f"【RSS・本文抽出で収集した直近トピック】\n"
        f"{chr(10).join(rss_lines) if rss_lines else '（RSS新着なし）'}\n\n"
        f"【Google検索で追加取材した最新トピック】\n"
        f"{web_notes or '（なし）'}\n\n"
        f"上記からVR演劇（VRChat / cluster / メタバース演劇）に関連する注目トピックを厳選し、"
        f"背景や見どころまで丁寧に解説した2,000〜3,200文字程度の教科書調まとめ記事を1本作成してください。"
    )

    ai = call_gemini_json(api_key, model, SYSTEM_PROMPT_ROUNDUP, user_prompt)
    title = ensure_unique_title(ai.get("title") or f"今週のVR演劇トピック解説まとめ（{date_label}号）", existing_titles, fallback_tag=date_label)
    existing_titles.insert(0, title)
    excerpt = strip_emojis(ai.get("excerpt") or "直近1週間のVR演劇・メタバース演劇の主要トピックと背景を丁寧に解説しました。")[:240]
    body = normalize_portal_markdown((ai.get("body") or "") + FOOTNOTE_TEXT, title=title, excerpt=excerpt)
    cat = str(ai.get("category", "NEWS")).upper().strip()
    if cat not in VALID_CATEGORIES:
        cat = "NEWS"

    cover_url = next((c["thumbnail"] for c in candidates if c.get("thumbnail")), "")

    payload = {
        "title": title,
        "category": cat,
        "author_name": strip_emojis(default_author)[:60],
        "cover_url": cover_url if cover_url.startswith("https://") else "",
        "video_url": "",
        "external_url": None,
        "source_service": "portal",
        "excerpt": excerpt,
        "body": body,
        "related_play_id": None,
        "is_featured": False,
        "is_published": auto_pub,
        "published_at": now_jst.isoformat(),
    }
    if author_id:
        payload["author_id"] = author_id

    if dry_run:
        print(f"[DRY-RUN] Roundup draft ({len(body)} chars): [{cat}] {title}")
        return payload

    row = sb.insert_article(payload)
    print(f"[OK] Saved roundup draft ({len(body)} chars): [{cat}] {title} -> id={row.get('id')}")
    return row or payload


def notify_discord(webhook_url: str, created_items: list[dict], portal_url: str):
    if not webhook_url or not created_items:
        return
    lines = [f"VR THEATER PORTAL に新しい記事下書きが {len(created_items)} 件追加されました。"]
    for item in created_items:
        body_len = len(item.get("body") or "")
        lines.append(f"- [{item.get('category', 'NEWS')}] {item.get('title', '')}（約{body_len}文字）")
    lines.append(f"管理画面で確認・公開: {portal_url}")
    try:
        http_json(webhook_url, method="POST", payload={"content": "\n".join(lines)}, timeout=15)
        print("[OK] Sent Discord notification.")
    except Exception as e:
        print(f"[WARN] Discord notification failed: {e}")


def refresh_existing_thumbnails(cfg: dict, sb: SupabaseAdmin | None, existing_rows: list[dict], candidates: list[dict], dry_run: bool) -> int:
    """すでに記事化されているアーカイブ・外部連携記事のサムネイルが更新されていた場合に自動追従してDBを更新する"""
    if not existing_rows:
        return 0

    rss_thumb_by_url: dict[str, str] = {}
    for it in candidates:
        u = (it.get("url") or "").split("#")[0].rstrip("/")
        if u and it.get("thumbnail"):
            rss_thumb_by_url[u] = it["thumbnail"]

    max_check = int(cfg.get("thumbnail_refresh_limit", 30))
    updated = 0
    checked_ext = 0

    for row in existing_rows:
        art_id = row.get("id")
        if not art_id:
            continue
        cur_cover = (row.get("cover_url") or "").strip()
        # Supabase Storageに直接アップロードした独自画像は上書きしない
        if "/storage/v1/object/public/" in cur_cover:
            continue

        video_url = (row.get("video_url") or "").strip()
        ext_url = (row.get("external_url") or "").strip()
        yt_id = extract_youtube_id(video_url) or extract_youtube_id(cur_cover)

        next_cover = ""
        if yt_id:
            watch_url = f"https://www.youtube.com/watch?v={yt_id}"
            if checked_ext < max_check or "?v=" in cur_cover:
                checked_ext += 1
                yt_page = fetch_page_details(watch_url)
                og_img = yt_page.get("image", "")
                if og_img.startswith("https://") and "?v=" not in og_img:
                    next_cover = og_img
            if not next_cover:
                next_cover = f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
        elif ext_url and ext_url.startswith("http"):
            norm_ext = ext_url.split("#")[0].rstrip("/")
            if checked_ext < max_check or norm_ext in rss_thumb_by_url:
                checked_ext += 1
                page = fetch_page_details(ext_url)
                next_cover = page.get("image") or rss_thumb_by_url.get(norm_ext, "")

        if next_cover and next_cover.startswith("https://") and next_cover != cur_cover:
            if dry_run:
                print(f"[DRY-RUN] Refresh thumbnail: {row.get('title', '')[:35]} -> {next_cover}")
                updated += 1
            elif sb:
                try:
                    sb.update_article_cover(art_id, next_cover)
                    print(f"[OK] Updated thumbnail: {row.get('title', '')[:35]} -> {next_cover}")
                    updated += 1
                except Exception as e:
                    print(f"[WARN] Failed to update thumbnail for {art_id}: {e}")

    print(f"[INFO] Existing article thumbnails refreshed: {updated}")
    return updated


def main():
    parser = argparse.ArgumentParser(description="VR THEATER PORTAL Auto Article Collector (Textbook Deep Edition)")
    parser.add_argument("--mode", choices=["individual", "roundup", "both", "refresh-thumbs"], default="individual")
    parser.add_argument("--config", default=str(Path(__file__).with_name("sources.json")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    sb_url = os.environ.get("SUPABASE_URL", "").strip()
    sb_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    portal_url = os.environ.get("PORTAL_URL", "https://metatheatervr.github.io/").strip()

    if args.mode != "refresh-thumbs" and not gemini_key:
        print("[ERROR] GEMINI_API_KEY is not set.", file=sys.stderr)
        sys.exit(1)
    if not args.dry_run and (not sb_url or not sb_key):
        print("[ERROR] SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required.", file=sys.stderr)
        sys.exit(1)

    sb = SupabaseAdmin(sb_url, sb_key) if (sb_url and sb_key) else None
    existing_urls, existing_titles, existing_rows = sb.get_existing_articles_meta() if sb else (set(), [], [])
    author_id = sb.get_default_author_id() if sb else None

    lookback = max(
        int(cfg.get("lookback_days_individual", 7)),
        int(cfg.get("lookback_days_roundup", 7)),
    )
    candidates = collect_candidates(cfg, lookback)

    # 既存記事のサムネイル更新チェックを自動実行
    refresh_existing_thumbnails(cfg, sb, existing_rows, candidates, args.dry_run)
    if args.mode == "refresh-thumbs":
        print("[DONE] Mode=refresh-thumbs completed.")
        return

    created_all = []
    if args.mode in ("individual", "both"):
        created_all.extend(
            generate_individual_drafts(cfg, sb, gemini_key, gemini_model, candidates, existing_urls, existing_titles, author_id, args.dry_run)
        )

    if args.mode in ("roundup", "both"):
        roundup = generate_roundup_draft(cfg, sb, gemini_key, gemini_model, candidates, existing_titles, author_id, args.dry_run)
        if roundup:
            created_all.append(roundup)

    if not args.dry_run and discord_url and created_all:
        notify_discord(discord_url, created_all, portal_url)

    print(f"[DONE] Mode={args.mode}, Created={len(created_all)}")


if __name__ == "__main__":
    main()
