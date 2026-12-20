"""Open Data API snapshot fetcher and field-level JSON diff detector."""

from __future__ import annotations

import json
import os
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TAIPEI_TZ = timezone(timedelta(hours=8))
USER_AGENT = "MOENV-Policy-Pulse-Radar/2.0 (+https://moenv-policy-pulse.pages.dev/radar/)"
PAGE_LIMIT = 1000


def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def _ssl_context() -> ssl.SSLContext:
    # Some Taiwan government endpoints intermittently fail strict intermediate chain checks in containers.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _norm_str(val: Any) -> str:
    if val is None:
        return ""
    return " ".join(str(val).strip().split())


def _ci_get(record: dict[str, Any], key: str) -> str:
    """Case-insensitive field lookup with exact match preference."""
    if key in record:
        return _norm_str(record[key])
    lk = key.lower()
    for k, v in record.items():
        if k.lower() == lk:
            return _norm_str(v)
    return ""


def fetch_paginated_api(
    endpoint: str,
    api_key: str | None = None,
    limit: int = PAGE_LIMIT,
    timeout: int = 30,
    retries: int = 3,
    max_pages: int = 50,
) -> list[dict[str, Any]]:
    """Fetch all records from a MOENV Open Data v2 JSON API endpoint."""
    key = api_key if api_key is not None else os.environ.get("MOENV_API_KEY", "").strip()
    all_records: list[dict[str, Any]] = []
    offset = 0
    ctx = _ssl_context()

    for _ in range(max_pages):
        params: dict[str, str] = {
            "format": "JSON",
            "limit": str(limit),
            "offset": str(offset),
        }
        if key:
            params["api_key"] = key
        sep = "&" if "?" in endpoint else "?"
        url = f"{endpoint}{sep}{urlencode(params)}"

        last_err: Exception | None = None
        payload: Any = None
        for attempt in range(retries):
            req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            try:
                with urlopen(req, timeout=timeout, context=ctx) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}")
                    raw = resp.read().decode("utf-8", errors="replace")
                    payload = json.loads(raw)
                    break
            except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError, RuntimeError) as exc:
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(min(10, 2 ** (attempt + 1)))
        if payload is None:
            raise RuntimeError(f"API fetch failed for {endpoint} (offset={offset}): {last_err}")

        if isinstance(payload, list):
            page = [r for r in payload if isinstance(r, dict)]
        elif isinstance(payload, dict):
            recs = payload.get("records")
            page = [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []
        else:
            page = []

        if not page:
            break
        all_records.extend(page)
        if len(page) < limit:
            break
        offset += len(page)

    return all_records


def normalize_records(
    records: list[dict[str, Any]],
    primary_keys: list[str],
    watch_fields: list[str],
) -> dict[str, dict[str, str]]:
    """Build deterministic sorted index dict keyed by composite primary key."""
    indexed: dict[str, dict[str, str]] = {}
    for rec in records:
        pk_parts = [_ci_get(rec, k) for k in primary_keys]
        pk = "||".join(pk_parts)
        if not pk.strip("|"):
            continue
        row: dict[str, str] = {}
        for k in primary_keys:
            row[k.lower()] = _ci_get(rec, k)
        for wf in watch_fields:
            row[wf.lower()] = _ci_get(rec, wf)
        # Disambiguate rare duplicate PKs deterministically
        final_pk = pk
        suffix = 2
        while final_pk in indexed and indexed[final_pk] != row:
            final_pk = f"{pk}#{suffix}"
            suffix += 1
        indexed[final_pk] = row
    return dict(sorted(indexed.items(), key=lambda kv: kv[0]))


def diff_snapshots(
    old_map: dict[str, dict[str, str]] | None,
    new_map: dict[str, dict[str, str]],
    primary_keys: list[str],
    watch_fields: list[str],
    drop_guard_ratio: float = 0.2,
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Compare normalized snapshots with Bootstrap and Drop Guard protections."""
    new_count = len(new_map)
    old_count = len(old_map) if old_map is not None else 0

    if new_count == 0:
        return {
            "status": "TRANSIENT_FAILURE",
            "reason": "API returned empty dataset (0 records).",
            "old_count": old_count,
            "new_count": 0,
            "added": [],
            "modified": [],
            "removed": [],
        }

    if old_map is None or bootstrap:
        return {
            "status": "BOOTSTRAP",
            "reason": "Baseline snapshot created (no alert emitted).",
            "old_count": old_count,
            "new_count": new_count,
            "added": [],
            "modified": [],
            "removed": [],
        }

    if old_count > 0 and new_count < old_count * (1.0 - drop_guard_ratio):
        drop_pct = (1.0 - new_count / old_count) * 100
        return {
            "status": "TRANSIENT_FAILURE",
            "reason": (
                f"Drop Guard triggered: record count dropped from {old_count} to {new_count} "
                f"(-{drop_pct:.1f}%, threshold > {drop_guard_ratio * 100:.0f}%). Snapshot preserved."
            ),
            "old_count": old_count,
            "new_count": new_count,
            "added": [],
            "modified": [],
            "removed": [],
        }

    pk_lower = [k.lower() for k in primary_keys]
    wf_lower = [w.lower() for w in watch_fields]

    added: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []

    for key, new_row in new_map.items():
        display_name = " / ".join(new_row.get(k, "") for k in pk_lower if new_row.get(k, "")) or key
        if key not in old_map:
            added.append({
                "key": key,
                "name": display_name,
                "change_type": "ADDED",
                "values": {wf: new_row.get(wf, "") for wf in wf_lower},
            })
        else:
            old_row = old_map[key]
            field_changes: list[dict[str, str]] = []
            for wf in wf_lower:
                ov = old_row.get(wf, "")
                nv = new_row.get(wf, "")
                if ov != nv:
                    field_changes.append({"field": wf, "old_value": ov, "new_value": nv})
            if field_changes:
                modified.append({
                    "key": key,
                    "name": display_name,
                    "change_type": "MODIFIED",
                    "changes": field_changes,
                })

    for key, old_row in old_map.items():
        if key not in new_map:
            display_name = " / ".join(old_row.get(k, "") for k in pk_lower if old_row.get(k, "")) or key
            removed.append({
                "key": key,
                "name": display_name,
                "change_type": "REMOVED",
                "values": {wf: old_row.get(wf, "") for wf in wf_lower},
            })

    return {
        "status": "CHANGED" if (added or modified or removed) else "UNCHANGED",
        "reason": "",
        "old_count": old_count,
        "new_count": new_count,
        "added": added,
        "modified": modified,
        "removed": removed,
    }


def build_api_events(
    target_id: str,
    agency: str,
    system_name: str,
    category: str,
    official_url: str,
    diff_result: dict[str, Any],
    batch_merge_threshold: int = 5,
    max_sample_rows: int = 10,
    sub_label: str = "",
) -> list[dict[str, Any]]:
    """Convert diff result into normalized radar events (with batch merging)."""
    events: list[dict[str, Any]] = []
    now = _now_iso()
    label = f"{system_name} — {sub_label}" if sub_label else system_name

    groups: list[tuple[str, list[dict[str, Any]], str]] = [
        ("ADDED", diff_result.get("added", []), "新增"),
        ("MODIFIED", diff_result.get("modified", []), "欄位變更"),
        ("REMOVED", diff_result.get("removed", []), "移除"),
    ]

    for change_type, items, zh_verb in groups:
        if not items:
            continue
        diff_rows: list[dict[str, str]] = []
        for it in items[:max_sample_rows]:
            if change_type == "MODIFIED":
                for ch in it.get("changes", []):
                    diff_rows.append({
                        "name": it["name"],
                        "change_type": change_type,
                        "field": ch["field"],
                        "old_value": ch["old_value"],
                        "new_value": ch["new_value"],
                    })
            elif change_type == "ADDED":
                vals = it.get("values", {})
                first_k = next(iter(vals), "")
                diff_rows.append({
                    "name": it["name"],
                    "change_type": change_type,
                    "field": first_k,
                    "old_value": "（無）",
                    "new_value": vals.get(first_k, "") if first_k else "新增資料列",
                })
            else:
                vals = it.get("values", {})
                first_k = next(iter(vals), "")
                diff_rows.append({
                    "name": it["name"],
                    "change_type": change_type,
                    "field": first_k,
                    "old_value": vals.get(first_k, "") if first_k else "既有資料列",
                    "new_value": "（已移除）",
                })

        merged = len(items) > batch_merge_threshold
        title = (
            f"{label}{zh_verb} {len(items)} 筆資料"
            if merged or len(items) > 1
            else f"{label}{zh_verb}：{items[0]['name']}"
        )
        default_sev = "HIGH" if change_type == "MODIFIED" else ("MEDIUM" if merged else "INFO")
        events.append({
            "event_id": f"{target_id}:{change_type}:{now.replace(':', '').replace('+', '_')}:{len(items)}",
            "detected_at": now,
            "target_id": target_id,
            "agency": agency,
            "system_name": label,
            "category": category,
            "change_type": change_type,
            "count": len(items),
            "merged_batch": merged,
            "title": title,
            "official_url": official_url,
            "diff_rows": diff_rows[:max_sample_rows],
            "severity": default_sev,
            "summary_zh": f"{label}偵測到{zh_verb} {len(items)} 筆資料（前版 {diff_result['old_count']} 筆 → 本版 {diff_result['new_count']} 筆）。",
            "impact_targets": ["企業碳管理人員", "碳足跡顧問", "政策研究人員"],
            "recommended_actions": [
                "前往官方資料集核對本次異動明細與生效日期。",
                "確認內部盤查係數庫或引用清單是否需要同步更新。",
            ],
        })
    return events
