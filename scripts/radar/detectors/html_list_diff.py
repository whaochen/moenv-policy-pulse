"""HTML announcement list extractor and hash-based diff detector."""

from __future__ import annotations

import hashlib
import re
import ssl
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

TAIPEI_TZ = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

DATE_RE = re.compile(r"(\d{3,4}[-/.年]\d{1,2}[-/.月]\d{1,2})")
SKIP_TEXTS = {
    "回首頁", "網站導覽", "隱私權", "資訊安全", "政府網站資料開放宣告",
    "更多", "more", "詳細內容", "前往", "English", "RSS", "意見信箱",
    "跳到主要內容區塊", "關閉", "搜尋", "友善列印",
}
SKIP_TAGS = {"script", "style", "noscript", "footer", "nav"}


def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch_html(url: str, timeout: int = 25, retries: int = 3) -> str:
    ctx = _ssl_context()
    last_err: Exception | None = None
    for attempt in range(retries):
        req = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.6"})
        try:
            with urlopen(req, timeout=timeout, context=ctx) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(min(8, 2 ** (attempt + 1)))
    raise RuntimeError(f"HTML fetch failed for {url}: {last_err}")


class _AnchorExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_a = False
        self._cur_href = ""
        self._cur_text: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v:
                    href = v.strip()
                    break
            if href and not href.startswith(("javascript:", "mailto:", "tel:", "#")):
                self._in_a = True
                self._cur_href = href
                self._cur_text = []

    def handle_data(self, data: str) -> None:
        if self._in_a and self._skip_depth == 0:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "a" and self._in_a:
            text = " ".join("".join(self._cur_text).split())
            if text:
                self.links.append((self._cur_href, text))
            self._in_a = False
            self._cur_href = ""
            self._cur_text = []


def _normalize_entry_hash(title: str, abs_url: str, date_str: str) -> str:
    # Remove noisy trailing view counters like "(1234)" or "瀏覽人次：123"
    cleaned_title = re.sub(r"(?:瀏覽(?:人次|數)?|點閱)\s*[:：]?\s*\d+", "", title)
    cleaned_title = re.sub(r"\s+", " ", cleaned_title).strip()
    payload = f"{date_str}|{cleaned_title}|{abs_url}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_announcements(
    html: str,
    base_url: str,
    include_keywords: list[str] | None = None,
    max_entries: int = 40,
) -> list[dict[str, str]]:
    parser = _AnchorExtractor()
    parser.feed(html)

    entries: list[dict[str, str]] = []
    seen_local: set[str] = set()
    keywords = [k.strip() for k in (include_keywords or []) if k.strip()]

    for href, raw_text in parser.links:
        text = re.sub(r"\s+", " ", raw_text).strip()
        if len(text) < 4 or text in SKIP_TEXTS:
            continue
        if re.fullmatch(r"[\d,.\s\-/]+", text):
            continue
        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in {"http", "https"}:
            continue
        if keywords and not any(kw in text or kw in abs_url for kw in keywords):
            continue
        m_date = DATE_RE.search(text)
        date_str = m_date.group(1) if m_date else ""
        h = _normalize_entry_hash(text, abs_url, date_str)
        if h in seen_local:
            continue
        seen_local.add(h)
        entries.append({
            "hash": h,
            "date": date_str,
            "title": text[:160],
            "url": abs_url,
        })
        if len(entries) >= max_entries:
            break

    return entries


def diff_html_entries(
    old_hashes: list[str] | None,
    new_entries: list[dict[str, str]],
    bootstrap: bool = False,
) -> dict[str, Any]:
    if not new_entries:
        return {
            "status": "TRANSIENT_FAILURE",
            "reason": "HTML extraction returned 0 announcement entries.",
            "old_count": len(old_hashes) if old_hashes is not None else 0,
            "new_count": 0,
            "added": [],
        }

    if old_hashes is None or bootstrap:
        return {
            "status": "BOOTSTRAP",
            "reason": "Baseline HTML entry hashes created.",
            "old_count": len(old_hashes) if old_hashes is not None else 0,
            "new_count": len(new_entries),
            "added": [],
        }

    seen = set(old_hashes)
    added = [e for e in new_entries if e["hash"] not in seen]
    return {
        "status": "CHANGED" if added else "UNCHANGED",
        "reason": "",
        "old_count": len(seen),
        "new_count": len(new_entries),
        "added": added,
    }


def build_html_events(
    target_id: str,
    agency: str,
    system_name: str,
    category: str,
    official_url: str,
    added_entries: list[dict[str, str]],
    batch_merge_threshold: int = 5,
    max_sample_rows: int = 10,
) -> list[dict[str, Any]]:
    if not added_entries:
        return []
    now = _now_iso()
    merged = len(added_entries) > batch_merge_threshold
    title = (
        f"{system_name}新增 {len(added_entries)} 則公告／法規異動"
        if merged or len(added_entries) > 1
        else f"{system_name}新公告：{added_entries[0]['title']}"
    )
    diff_rows = [
        {
            "name": e["title"],
            "change_type": "NEW_ANNOUNCEMENT",
            "field": e["date"] or "公告",
            "old_value": "（未收錄）",
            "new_value": e["url"],
        }
        for e in added_entries[:max_sample_rows]
    ]
    return [{
        "event_id": f"{target_id}:NEW_ANNOUNCEMENT:{now.replace(':', '').replace('+', '_')}:{len(added_entries)}",
        "detected_at": now,
        "target_id": target_id,
        "agency": agency,
        "system_name": system_name,
        "category": category,
        "change_type": "NEW_ANNOUNCEMENT",
        "count": len(added_entries),
        "merged_batch": merged,
        "title": title,
        "official_url": added_entries[0]["url"] if len(added_entries) == 1 else official_url,
        "diff_rows": diff_rows,
        "severity": "MEDIUM",
        "summary_zh": f"{system_name}偵測到 {len(added_entries)} 則新公告或法規動態。",
        "impact_targets": ["法規遵循人員", "企業永續團隊", "政策研究人員"],
        "recommended_actions": [
            "開啟官方公告頁面確認內容與適用時程。",
            "評估是否需調整內部申報或作業規範。",
        ],
    }]
