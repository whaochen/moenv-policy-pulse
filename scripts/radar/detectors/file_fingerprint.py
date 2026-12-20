"""Silent file replacement detector using HTTP HEAD + streaming SHA-256."""

from __future__ import annotations

import hashlib
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

TAIPEI_TZ = timezone(timedelta(hours=8))
USER_AGENT = "MOENV-Policy-Pulse-Radar/2.0 (+https://moenv-policy-pulse.pages.dev/radar/)"


def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _head_metadata(url: str, timeout: int = 15, retries: int = 2) -> dict[str, str]:
    ctx = _ssl_context()
    last_err: Exception | None = None
    for attempt in range(retries):
        req = Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(req, timeout=timeout, context=ctx) as resp:
                return {
                    "etag": (resp.headers.get("ETag") or "").strip(),
                    "last_modified": (resp.headers.get("Last-Modified") or "").strip(),
                    "content_length": (resp.headers.get("Content-Length") or "").strip(),
                }
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(1.5)
    raise RuntimeError(f"HEAD failed for {url}: {last_err}")


def _stream_sha256(url: str, timeout: int = 30) -> tuple[str, int]:
    ctx = _ssl_context()
    req = Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    total = 0
    with urlopen(req, timeout=timeout, context=ctx) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def check_watch_files(
    watch_files: list[dict[str, str]],
    old_fingerprints: dict[str, dict[str, Any]] | None,
    bootstrap: bool = False,
    head_timeout: int = 15,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Check watch_files via HEAD first; download for SHA-256 only when needed."""
    old_map = old_fingerprints or {}
    new_map: dict[str, dict[str, Any]] = {}
    replaced: list[dict[str, Any]] = []
    errors: list[str] = []

    for wf in watch_files:
        url = (wf.get("url") or "").strip()
        label = (wf.get("label") or url).strip()
        if not url:
            continue
        prev = old_map.get(url)
        try:
            meta = _head_metadata(url, timeout=head_timeout, retries=max_retries)
            headers_present = bool(meta["etag"] or meta["last_modified"])
            headers_match = (
                prev is not None
                and headers_present
                and prev.get("etag") == meta["etag"]
                and prev.get("last_modified") == meta["last_modified"]
                and prev.get("content_length") == meta["content_length"]
            )
            if headers_match:
                new_map[url] = {**prev, "checked_at": _now_iso()}
                continue

            sha256, byte_size = _stream_sha256(url)
            new_entry = {
                "label": label,
                "url": url,
                "etag": meta["etag"],
                "last_modified": meta["last_modified"],
                "content_length": meta["content_length"] or str(byte_size),
                "sha256": sha256,
                "checked_at": _now_iso(),
            }
            new_map[url] = new_entry
            if prev is not None and not bootstrap and prev.get("sha256") and prev.get("sha256") != sha256:
                replaced.append({
                    "label": label,
                    "url": url,
                    "old_sha256": prev["sha256"][:12],
                    "new_sha256": sha256[:12],
                    "last_modified": meta["last_modified"],
                })
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            if prev is not None:
                new_map[url] = prev

    return {
        "fingerprints": new_map,
        "replaced": replaced,
        "errors": errors,
    }


def build_file_events(
    target_id: str,
    agency: str,
    system_name: str,
    category: str,
    replaced_files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    now = _now_iso()
    events: list[dict[str, Any]] = []
    for rf in replaced_files:
        events.append({
            "event_id": f"{target_id}:FILE_REPLACED:{rf['new_sha256']}",
            "detected_at": now,
            "target_id": target_id,
            "agency": agency,
            "system_name": system_name,
            "category": category or "檔案換版",
            "change_type": "FILE_REPLACED",
            "count": 1,
            "merged_batch": False,
            "title": f"{system_name}檔案靜默換版：{rf['label']}",
            "official_url": rf["url"],
            "diff_rows": [{
                "name": rf["label"],
                "change_type": "FILE_REPLACED",
                "field": "SHA-256",
                "old_value": rf["old_sha256"],
                "new_value": rf["new_sha256"],
            }],
            "severity": "HIGH",
            "summary_zh": f"偵測到官方檔案「{rf['label']}」內容指紋變更（SHA-256 {rf['old_sha256']} → {rf['new_sha256']}）。",
            "impact_targets": ["法規遵循人員", "碳管理承辦人"],
            "recommended_actions": [
                "重新下載最新版官方檔案並比對異動條文或表格欄位。",
            ],
        })
    return events
