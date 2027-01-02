#!/usr/bin/env python3
"""
VR THEATER PORTAL - 自動記事収集・AI下書き生成パイプライン
- 個別記事モード (individual): noteタグRSS / YouTubeチャンネルRSS / 外部RSSから新着を取得し1件=1記事で下書き作成
- 週次まとめモード (roundup): 直近7日間の話題 + Gemini Web検索で「今週のVR演劇トピックまとめ」を1本に束ねて下書き作成
- 両方モード (both): 個別記事とまとめ記事を連続実行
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
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

JST = datetime.timezone(datetime.timedelta(hours=9))
USER_AGENT = "VRTheaterPortalBot/1.0 (+https://metatheatervr.github.io/)"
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


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    s = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.S | re.I)
    s = re.sub(r"<style\b[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def http_get_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ja,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def http_json(url: str, method: str = "GET", headers: dict | None = None, payload: dict | None = None, timeout: int = 45):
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
            dt = dt.replace(tzinfo=JST)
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


def fetch_ogp(url: str) -> dict:
    """ページのOGP画像・説明文を軽量取得（失敗時は空dict）"""
    if not url or "news.google.com" in url:
        return {}
    try:
        text = http_get_text(url, timeout=12)[:120000]
    except Exception:
        return {}

    def find_meta(prop_or_name: str) -> str:
        patterns = [
            rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop_or_name)}["\'][^>]+content=["\']([^"\']+)["\']',
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop_or_name)}["\']',
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if m:
                return html.unescape(m.group(1)).strip()
        return ""

    image = find_meta("og:image") or find_meta("twitter:image")
    if image and not image.startswith("https://"):
        image = ""
    desc = find_meta("og:description") or find_meta("description")
    return {"image": image, "description": desc}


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
                    "summary": summary[:1200],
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
                "summary": desc[:1200],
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
        if norm_url not in dedup:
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

    def get_existing_article_urls(self) -> set[str]:
        endpoint = f"{self.base}/rest/v1/articles?select=external_url,video_url,title&order=published_at.desc&limit=500"
        _, rows = http_json(endpoint, headers=self.headers)
        urls = set()
        for r in rows or []:
            for k in ("external_url", "video_url"):
                val = (r.get(k) or "").strip().split("#")[0].rstrip("/")
                if val:
                    urls.add(val)
        return urls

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
# Gemini API ヘルパー
# =========================================================================
def call_gemini_json(api_key: str, model: str, system_instruction: str, user_prompt: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    body = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.35,
            "responseMimeType": "application/json",
        },
    }
    _, res = http_json(url, method="POST", payload=body, timeout=60)
    parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    raw_text = "".join(p.get("text", "") for p in parts).strip()
    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.S).strip()
    return json.loads(raw_text)


def call_gemini_web_search(api_key: str, model: str, queries: list[str]) -> str:
    """Gemini の Google検索グラウンディングで直近1週間のVR演劇の話題を補完収集"""
    if not queries:
        return ""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    today_str = datetime.datetime.now(JST).strftime("%Y年%m月%d日")
    prompt = (
        f"今日の日付は {today_str} です。\n"
        f"以下のキーワードに関連する、直近1週間以内のVR演劇・VRChat演劇・cluster演劇の公演告知・イベント・話題をGoogle検索で調べ、"
        f"確認できた事実のみを箇条書きで最大5件まとめてください。\n"
        f"検索テーマ: {', '.join(queries)}\n"
        f"注意: 推測や創作は絶対に行わず、確認できた公開情報とURLのみ記載してください。絵文字は使わないでください。"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.2},
    }
    try:
        _, res = http_json(url, method="POST", payload=body, timeout=60)
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return strip_emojis("".join(p.get("text", "") for p in parts))
    except Exception as e:
        print(f"[WARN] Gemini web search skipped: {e}")
        return ""


SYSTEM_PROMPT_INDIVIDUAL = """あなたはVR演劇カルチャーポータル「VR THEATER PORTAL」の編集者です。
提供された公開情報（タイトル・要約・URL）をもとに、観劇者が元記事や配信を見たくなる「紹介・キュレーション記事」を日本語で作成してください。

厳守ルール:
1. 元テキストに書かれていない日時・料金・キャスト名・ストーリー詳細は絶対に推測・創作しないこと。
2. 元記事の全文コピーや盗用を避け、要点を紹介して元記事／公式動画へ送客する構成にすること。
3. 絵文字・記号装飾（★・♥・▶等）は一切使わないこと。
4. 本文の記法は当サイト対応の書式のみ使用すること:
   - 見出し: ## 見出し名
   - 箇条書き: - 項目
   - 強調: **重要な語句**
   - 引用: > 引用文
5. VR演劇（VRChat / cluster / メタバース演劇・イマーシブ・朗読劇・舞台演出等）と無関係な記事だった場合は relevant を false にすること。

必ず以下のJSON形式のみを出力してください:
{
  "relevant": true,
  "category": "REPORT | VIDEO | NEWS | INTERVIEW | FEATURE | GUIDE のいずれか1つ",
  "title": "ポータル掲載用の簡潔で魅力的なタイトル（55文字以内・絵文字なし）",
  "excerpt": "一覧カード用のリード文（90〜130文字・絵文字なし）",
  "body": "記事本文（## 見出し、- 箇条書き、段落を使って300〜600文字程度。末尾に元記事・配信の確認案内を含める）"
}"""


SYSTEM_PROMPT_ROUNDUP = """あなたはVR演劇カルチャーポータル「VR THEATER PORTAL」の編集長です。
直近1週間に収集されたVR演劇（VRChat / cluster / メタバース演劇）のトピック一覧をもとに、
観劇者が今週の動きを3分で把握できる「週次まとめ記事」を日本語で作成してください。

厳守ルール:
1. 提供された情報にない日時・料金・キャスト・URLを絶対に捏造しないこと。
2. 各トピックごとに必ず「見どころ」と出典URLを明記し、元の発信者・劇団へ送客すること。
3. 絵文字・記号装飾（★・♥・▶等）は一切使わないこと。
4. 本文は当サイト対応の書式（## 見出し / - 箇条書き / **太字**）のみで整えること。

必ず以下のJSON形式のみを出力してください:
{
  "title": "今週のVR演劇トピックまとめ（YYYY/MM/DD号）形式のタイトル（55文字以内）",
  "category": "NEWS",
  "excerpt": "今週の注目ポイントをまとめたリード文（100〜140文字）",
  "body": "まとめ記事本文（導入 + トピック別の ## 見出し + 出典URL + 今週の編集後記）"
}"""

FOOTNOTE_TEXT = (
    "\n\n## 掲載情報について\n"
    "この記事は公開情報をもとに自動収集・紹介しています。"
    "掲載内容の修正・削除、またはフライヤー画像・チケット予約枠・キャスト情報の追加登録は、"
    "当サイトの主催者管理画面またはお問い合わせ窓口からいつでもご連絡いただけます。"
)


def generate_individual_drafts(cfg: dict, sb: SupabaseAdmin, api_key: str, model: str, candidates: list[dict], existing_urls: set[str], author_id: str | None, dry_run: bool) -> list[dict]:
    created = []
    limit = int(cfg.get("max_individual_per_run", 3))
    auto_pub = bool(cfg.get("auto_publish", False))
    default_author = cfg.get("author_name_individual", "VR THEATER 編集部（自動収集）")

    for item in candidates:
        if len(created) >= limit:
            break
        norm_url = item["url"].split("#")[0].rstrip("/")
        if norm_url in existing_urls:
            continue

        ogp = fetch_ogp(item["url"])
        cover_url = item["thumbnail"] or ogp.get("image", "")
        summary = item["summary"] or ogp.get("description", "")

        user_prompt = (
            f"媒体: {item['source_service']}\n"
            f"動画コンテンツか: {'はい' if item['is_video'] else 'いいえ'}\n"
            f"発信者名: {item['author'] or '不明'}\n"
            f"公開日時: {item['published_at'].strftime('%Y-%m-%d %H:%M JST')}\n"
            f"元タイトル: {item['title']}\n"
            f"元URL: {item['url']}\n"
            f"概要テキスト:\n{summary[:1000] or '（概要テキストなし。タイトルと媒体名から事実の範囲内でのみ紹介してください）'}"
        )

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

        title = strip_emojis(ai.get("title") or item["title"])[:100]
        excerpt = strip_emojis(ai.get("excerpt") or summary[:120])[:240]
        body = strip_emojis(ai.get("body") or "") + FOOTNOTE_TEXT

        payload = {
            "title": title,
            "category": cat,
            "author_name": strip_emojis(item["author"] or default_author)[:60],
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
            print(f"[DRY-RUN] Individual draft: [{cat}] {title} ({item['url']})")
            created.append(payload)
        else:
            row = sb.insert_article(payload)
            existing_urls.add(norm_url)
            print(f"[OK] Saved individual draft: [{cat}] {title} -> id={row.get('id')}")
            created.append(row or payload)

    return created


def generate_roundup_draft(cfg: dict, sb: SupabaseAdmin, api_key: str, model: str, candidates: list[dict], author_id: str | None, dry_run: bool) -> dict | None:
    now_jst = datetime.datetime.now(JST)
    date_label = now_jst.strftime("%Y/%m/%d")
    auto_pub = bool(cfg.get("auto_publish", False))
    default_author = cfg.get("author_name_roundup", "VR THEATER 編集部")

    # RSS候補（最大12件）＋ Web検索グラウンディング補完
    rss_lines = []
    for idx, it in enumerate(candidates[:12], 1):
        rss_lines.append(
            f"{idx}. [{it['source_service']}] {it['title']}\n"
            f"   URL: {it['url']}\n"
            f"   日時: {it['published_at'].strftime('%Y-%m-%d')}\n"
            f"   概要: {(it['summary'] or '')[:220]}"
        )

    web_notes = call_gemini_web_search(api_key, model, cfg.get("web_search_queries_for_roundup", []))

    if not rss_lines and not web_notes:
        print("[INFO] No topics available for weekly roundup.")
        return None

    user_prompt = (
        f"発行日: {date_label}（今週のVR演劇トピックまとめ）\n\n"
        f"【RSSで収集した直近トピック】\n"
        f"{chr(10).join(rss_lines) if rss_lines else '（RSS新着なし）'}\n\n"
        f"【Web検索で補完した最新トピック】\n"
        f"{web_notes or '（なし）'}\n\n"
        f"上記からVR演劇（VRChat / cluster / メタバース演劇）に関連する注目トピックを厳選して1本のまとめ記事を作成してください。"
    )

    ai = call_gemini_json(api_key, model, SYSTEM_PROMPT_ROUNDUP, user_prompt)
    title = strip_emojis(ai.get("title") or f"今週のVR演劇トピックまとめ（{date_label}号）")[:100]
    excerpt = strip_emojis(ai.get("excerpt") or "直近1週間のVR演劇・メタバース演劇の注目トピックをまとめました。")[:240]
    body = strip_emojis(ai.get("body") or "") + FOOTNOTE_TEXT
    cat = str(ai.get("category", "NEWS")).upper().strip()
    if cat not in VALID_CATEGORIES:
        cat = "NEWS"

    # 代表サムネイルがあれば採用
    cover_url = next((c["thumbnail"] for c in candidates if c.get("thumbnail")), "")

    payload = {
        "title": title,
        "category": cat,
        "author_name": default_author,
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
        print(f"[DRY-RUN] Roundup draft: [{cat}] {title}")
        return payload

    row = sb.insert_article(payload)
    print(f"[OK] Saved roundup draft: [{cat}] {title} -> id={row.get('id')}")
    return row or payload


def notify_discord(webhook_url: str, created_items: list[dict], portal_url: str):
    if not webhook_url or not created_items:
        return
    lines = [f"VR THEATER PORTAL に新しい記事下書きが {len(created_items)} 件追加されました。"]
    for item in created_items:
        lines.append(f"- [{item.get('category', 'NEWS')}] {item.get('title', '')}")
    lines.append(f"管理画面で確認・公開: {portal_url}")
    try:
        http_json(webhook_url, method="POST", payload={"content": "\n".join(lines)}, timeout=15)
        print("[OK] Sent Discord notification.")
    except Exception as e:
        print(f"[WARN] Discord notification failed: {e}")


def main():
    parser = argparse.ArgumentParser(description="VR THEATER PORTAL Auto Article Collector")
    parser.add_argument("--mode", choices=["individual", "roundup", "both"], default="individual")
    parser.add_argument("--config", default=str(Path(__file__).with_name("sources.json")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    sb_url = os.environ.get("SUPABASE_URL", "").strip()
    sb_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    portal_url = os.environ.get("PORTAL_URL", "https://metatheatervr.github.io/").strip()

    if not gemini_key:
        print("[ERROR] GEMINI_API_KEY is not set.", file=sys.stderr)
        sys.exit(1)
    if not args.dry_run and (not sb_url or not sb_key):
        print("[ERROR] SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required.", file=sys.stderr)
        sys.exit(1)

    sb = SupabaseAdmin(sb_url, sb_key) if (sb_url and sb_key) else None
    existing_urls = sb.get_existing_article_urls() if sb else set()
    author_id = sb.get_default_author_id() if sb else None

    lookback = max(
        int(cfg.get("lookback_days_individual", 7)),
        int(cfg.get("lookback_days_roundup", 7)),
    )
    candidates = collect_candidates(cfg, lookback)

    created_all = []
    if args.mode in ("individual", "both"):
        created_all.extend(
            generate_individual_drafts(cfg, sb, gemini_key, gemini_model, candidates, existing_urls, author_id, args.dry_run)
        )

    if args.mode in ("roundup", "both"):
        roundup = generate_roundup_draft(cfg, sb, gemini_key, gemini_model, candidates, author_id, args.dry_run)
        if roundup:
            created_all.append(roundup)

    if not args.dry_run and discord_url and created_all:
        notify_discord(discord_url, created_all, portal_url)

    print(f"[DONE] Mode={args.mode}, Created={len(created_all)}")


if __name__ == "__main__":
    main()
