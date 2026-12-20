#!/usr/bin/env python3
"""Main controller for Environmental Intelligence Radar (Phase 2)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

RADAR_SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = RADAR_SCRIPT_DIR.parents[1]
if str(RADAR_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(RADAR_SCRIPT_DIR))

import ai_enricher  # noqa: E402
import send_email_digest  # noqa: E402
from detectors import api_snapshot_diff as api_det  # noqa: E402
from detectors import file_fingerprint as file_det  # noqa: E402
from detectors import html_list_diff as html_det  # noqa: E402

TAIPEI_TZ = timezone(timedelta(hours=8))
RADAR_DIR = REPO_ROOT / "data" / "radar"
REGISTRY_PATH = RADAR_DIR / "radar_registry.json"
SNAPSHOTS_DIR = RADAR_DIR / "snapshots"
EVENTS_DIR = RADAR_DIR / "events"
PENDING_PATH = RADAR_DIR / "pending_digest.json"
HEALTH_PATH = RADAR_DIR / "health.json"
LATEST_PATH = RADAR_DIR / "latest.json"


def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def load_local_env() -> None:
    """Load local .env / key.env into os.environ without overwriting existing vars."""
    for fn in (".env", "key.env"):
        p = REPO_ROOT / fn
        if not p.is_file():
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ and v:
                    os.environ[k] = v
        except OSError:
            continue


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _update_health_entry(
    health_targets: dict[str, Any],
    tid: str,
    status: str,
    record_count: int | None = None,
    error_msg: str = "",
) -> None:
    now = _now_iso()
    prev = health_targets.get(tid, {})
    consecutive_failures = int(prev.get("consecutive_failures", 0))
    if status == "TRANSIENT_FAILURE":
        consecutive_failures += 1
        last_success = prev.get("last_success_at", "")
        last_count = prev.get("last_record_count", 0)
    else:
        consecutive_failures = 0
        last_success = now
        last_count = record_count if record_count is not None else prev.get("last_record_count", 0)

    health_targets[tid] = {
        "status": status,
        "last_checked_at": now,
        "last_success_at": last_success,
        "last_record_count": last_count,
        "consecutive_failures": consecutive_failures,
        "last_error": error_msg,
    }


def _run_target(
    target: dict[str, Any],
    defaults: dict[str, Any],
    bootstrap: bool,
    dry_run: bool,
) -> tuple[str, int, list[dict[str, Any]], str]:
    tid = target["id"]
    mtype = target["monitor_type"]
    agency = target.get("agency", "")
    name = target.get("name", tid)
    category = target.get("category", "公告")
    official_url = target.get("official_url", target.get("endpoint", ""))
    drop_ratio = float(target.get("drop_guard_ratio", defaults.get("drop_guard_ratio", 0.2)))
    batch_thresh = int(defaults.get("batch_merge_threshold", 5))
    max_samples = int(defaults.get("max_sample_rows", 10))
    timeout = int(defaults.get("http_timeout_seconds", 30))
    head_timeout = int(defaults.get("head_timeout_seconds", 15))
    retries = int(defaults.get("max_retries", 3))

    snap_path = SNAPSHOTS_DIR / f"{tid}.json"
    old_snap = load_json(snap_path, None)
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    total_count = 0
    new_snap: dict[str, Any] = dict(old_snap) if isinstance(old_snap, dict) else {}
    overall_status = "UNCHANGED"

    # 1. Pure API snapshot diff
    if mtype == "api_snapshot_diff":
        try:
            records = api_det.fetch_paginated_api(target["endpoint"], timeout=timeout, retries=retries)
            pk = target.get("primary_keys", [])
            wf = target.get("watch_fields", [])
            new_map = api_det.normalize_records(records, pk, wf)
            old_map = old_snap.get("records") if isinstance(old_snap, dict) else None
            diff_res = api_det.diff_snapshots(old_map, new_map, pk, wf, drop_ratio, bootstrap=bootstrap)
            total_count = diff_res["new_count"]
            if diff_res["status"] == "TRANSIENT_FAILURE":
                return "TRANSIENT_FAILURE", total_count, [], diff_res["reason"]
            overall_status = diff_res["status"]
            if diff_res["status"] == "CHANGED":
                events.extend(api_det.build_api_events(
                    tid, agency, name, category, official_url, diff_res, batch_thresh, max_samples
                ))
            new_snap = {
                "target_id": tid,
                "updated_at": _now_iso(),
                "record_count": len(new_map),
                "records": new_map,
            }
            if not dry_run:
                save_json(snap_path, new_snap)
        except Exception as exc:
            return "TRANSIENT_FAILURE", 0, [], str(exc)
        return overall_status, total_count, events, ""

    # 2. HTML list (+ optional file head / multi API sources)
    if mtype in {"html_list_diff", "html_list_and_file_head", "html_list_and_api_diff"}:
        html_ok = False
        try:
            html_body = html_det.fetch_html(target["endpoint"], timeout=timeout, retries=retries)
            entries = html_det.extract_announcements(
                html_body,
                target["endpoint"],
                include_keywords=target.get("link_include_keywords"),
                max_entries=int(target.get("max_entries", 40)),
            )
            old_hashes = old_snap.get("seen_hashes") if isinstance(old_snap, dict) else None
            h_res = html_det.diff_html_entries(old_hashes, entries, bootstrap=bootstrap)
            if h_res["status"] == "TRANSIENT_FAILURE":
                errors.append(h_res["reason"])
            else:
                html_ok = True
                total_count += len(entries)
                merged_hashes = sorted(set((old_hashes or [])) | {e["hash"] for e in entries})
                new_snap["seen_hashes"] = merged_hashes
                new_snap["entries"] = entries
                if h_res["status"] == "BOOTSTRAP":
                    overall_status = "BOOTSTRAP"
                elif h_res["status"] == "CHANGED":
                    overall_status = "CHANGED"
                    events.extend(html_det.build_html_events(
                        tid, agency, name, category, official_url, h_res["added"], batch_thresh, max_samples
                    ))
        except Exception as exc:
            errors.append(f"HTML error: {exc}")

        if mtype == "html_list_and_file_head":
            wfiles = target.get("watch_files") or []
            if wfiles:
                old_fp = old_snap.get("file_fingerprints") if isinstance(old_snap, dict) else None
                f_res = file_det.check_watch_files(wfiles, old_fp, bootstrap=bootstrap, head_timeout=head_timeout, max_retries=2)
                new_snap["file_fingerprints"] = f_res["fingerprints"]
                if f_res["errors"]:
                    errors.extend(f_res["errors"])
                if f_res["replaced"]:
                    overall_status = "CHANGED"
                    events.extend(file_det.build_file_events(tid, agency, name, "檔案換版", f_res["replaced"]))

        if mtype == "html_list_and_api_diff":
            api_sources = target.get("api_sources") or []
            old_apis = (old_snap.get("api_sources") if isinstance(old_snap, dict) else None) or {}
            new_apis: dict[str, Any] = dict(old_apis)
            for src in api_sources:
                sid = src["sub_id"]
                slabel = src.get("label", sid)
                try:
                    recs = api_det.fetch_paginated_api(src["endpoint"], timeout=timeout, retries=retries)
                    spk = src.get("primary_keys", [])
                    swf = src.get("watch_fields", [])
                    new_map = api_det.normalize_records(recs, spk, swf)
                    old_map = old_apis.get(sid, {}).get("records") if isinstance(old_apis.get(sid), dict) else None
                    d_res = api_det.diff_snapshots(old_map, new_map, spk, swf, drop_ratio, bootstrap=bootstrap)
                    if d_res["status"] == "TRANSIENT_FAILURE":
                        errors.append(f"{sid}: {d_res['reason']}")
                    else:
                        total_count += len(new_map)
                        new_apis[sid] = {
                            "updated_at": _now_iso(),
                            "record_count": len(new_map),
                            "records": new_map,
                        }
                        if d_res["status"] == "BOOTSTRAP" and overall_status == "UNCHANGED":
                            overall_status = "BOOTSTRAP"
                        elif d_res["status"] == "CHANGED":
                            overall_status = "CHANGED"
                            events.extend(api_det.build_api_events(
                                tid, agency, name, category, src["endpoint"], d_res, batch_thresh, max_samples, sub_label=slabel
                            ))
                except Exception as exc:
                    errors.append(f"{sid}: {exc}")
            new_snap["api_sources"] = new_apis

        if not html_ok and total_count == 0:
            return "TRANSIENT_FAILURE", 0, [], "; ".join(errors) or "Target check failed."

        new_snap["target_id"] = tid
        new_snap["updated_at"] = _now_iso()
        new_snap["record_count"] = total_count
        if not dry_run:
            save_json(snap_path, new_snap)
        return overall_status, total_count, events, "; ".join(errors)

    return "TRANSIENT_FAILURE", 0, [], f"Unsupported monitor_type: {mtype}"


def _recent_events(limit: int = 50) -> list[dict[str, Any]]:
    if not EVENTS_DIR.is_dir():
        return []
    all_evs: list[dict[str, Any]] = []
    for p in sorted(EVENTS_DIR.glob("*.json"), reverse=True):
        data = load_json(p, [])
        if isinstance(data, list):
            all_evs.extend(data)
    all_evs.sort(key=lambda e: str(e.get("detected_at", "")), reverse=True)
    return all_evs[:limit]


def run_scan(bootstrap: bool = False, dry_run: bool = False) -> int:
    load_local_env()
    registry = load_json(REGISTRY_PATH, {"defaults": {}, "targets": []})
    defaults = registry.get("defaults") or {}
    targets = registry.get("targets") or []
    health = load_json(HEALTH_PATH, {"last_scan_at": "", "targets": {}})
    health_targets: dict[str, Any] = dict(health.get("targets") or {})
    pending = load_json(PENDING_PATH, {"updated_at": "", "items": []})
    pending_items: list[dict[str, Any]] = list(pending.get("items") or [])

    now = _now_iso()
    ym = datetime.now(TAIPEI_TZ).strftime("%Y-%m")
    month_events_path = EVENTS_DIR / f"{ym}.json"
    month_events: list[dict[str, Any]] = load_json(month_events_path, [])
    detected_this_run: list[dict[str, Any]] = []

    enabled_targets = [t for t in targets if t.get("enabled")]
    print(f"[RADAR] Starting scan ({len(enabled_targets)} enabled targets, bootstrap={bootstrap}, dry_run={dry_run})")

    for target in enabled_targets:
        tid = target["id"]
        status, count, evs, err = _run_target(target, defaults, bootstrap=bootstrap, dry_run=dry_run)
        _update_health_entry(health_targets, tid, status, record_count=count, error_msg=err)
        print(f"  - {tid}: {status} (records={count}, events={len(evs)}){f' [{err}]' if err else ''}")
        if evs and not bootstrap:
            detected_this_run.extend(evs)

    if detected_this_run:
        detected_this_run = ai_enricher.enrich_events(detected_this_run)
        month_events.extend(detected_this_run)
        pending_items.extend(detected_this_run)

    healthy_count = sum(
        1 for t in enabled_targets
        if health_targets.get(t["id"], {}).get("status") != "TRANSIENT_FAILURE"
    )
    new_health = {
        "last_scan_at": now,
        "enabled_count": len(enabled_targets),
        "healthy_count": healthy_count,
        "targets": health_targets,
    }

    # Build latest.json for frontend /radar/ and rss.xml
    recent = _recent_events(50) if not detected_this_run else (list(reversed(detected_this_run)) + _recent_events(50))
    # Deduplicate by event_id
    dedup_recent: list[dict[str, Any]] = []
    seen_eids: set[str] = set()
    for ev in recent:
        eid = str(ev.get("event_id", ""))
        if eid and eid in seen_eids:
            continue
        if eid:
            seen_eids.add(eid)
        dedup_recent.append(ev)

    cutoff_30d = (datetime.now(TAIPEI_TZ) - timedelta(days=30)).isoformat(timespec="seconds")
    events_30d = sum(1 for ev in dedup_recent if str(ev.get("detected_at", "")) >= cutoff_30d)

    latest_payload = {
        "generated_at": now,
        "total_registered": len(targets),
        "enabled_count": len(enabled_targets),
        "healthy_count": healthy_count,
        "events_last_30d": events_30d,
        "pending_digest_count": len(pending_items),
        "recent_events": dedup_recent[:50],
        "health": new_health,
    }

    if not dry_run:
        save_json(HEALTH_PATH, new_health)
        save_json(LATEST_PATH, latest_payload)
        if bootstrap and not PENDING_PATH.is_file():
            save_json(PENDING_PATH, {"updated_at": now, "items": []})
        if detected_this_run:
            save_json(month_events_path, month_events)
            save_json(PENDING_PATH, {"updated_at": now, "items": pending_items})
    else:
        print(f"[DRY-RUN] Would emit {len(detected_this_run)} event(s); no files overwritten.")

    print(f"[RADAR] Scan complete: {healthy_count}/{len(enabled_targets)} healthy, {len(detected_this_run)} new event(s).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Environmental Intelligence Radar controller.")
    parser.add_argument(
        "--mode",
        choices=("scan", "digest", "scan_and_digest"),
        default="scan",
        help="Operation mode.",
    )
    parser.add_argument("--bootstrap", action="store_true", help="Create baseline snapshots without emitting alerts.")
    parser.add_argument("--dry-run", action="store_true", help="Run without modifying snapshots/events or sending email.")
    parser.add_argument("--force-digest", action="store_true", help="Force test email even if pending queue is empty.")
    args = parser.parse_args()

    rc = 0
    if args.mode in {"scan", "scan_and_digest"}:
        rc = run_scan(bootstrap=args.bootstrap, dry_run=args.dry_run)
    if args.mode in {"digest", "scan_and_digest"} and rc == 0:
        rc = send_email_digest.send_digest(dry_run=args.dry_run, force_digest=args.force_digest)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
