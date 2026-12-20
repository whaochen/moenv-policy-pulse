#!/usr/bin/env python3
"""Daily evening Email digest sender for Environmental Intelligence Radar."""

from __future__ import annotations

import argparse
import html
import json
import os
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
RADAR_DIR = REPO_ROOT / "data" / "radar"
PENDING_PATH = RADAR_DIR / "pending_digest.json"
HEALTH_PATH = RADAR_DIR / "health.json"
SITE_RADAR_URL = "https://moenv-policy-pulse.pages.dev/radar/"

TAIPEI_TZ = timezone(timedelta(hours=8))
SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "INFO": 3}
SEVERITY_COLORS = {
    "CRITICAL": ("#991B1B", "#FEE2E2"),
    "HIGH": ("#B45309", "#FEF3C7"),
    "MEDIUM": ("#0F4C3A", "#E8F3EE"),
    "INFO": ("#374151", "#F3F4F6"),
}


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


def sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda ev: (SEVERITY_ORDER.get(str(ev.get("severity", "INFO")).upper(), 9), ev.get("detected_at", "")),
    )


def build_subject(items: list[dict[str, Any]], date_label: str) -> str:
    critical_count = sum(1 for it in items if str(it.get("severity", "")).upper() == "CRITICAL")
    return f"[環策晧脈雷達] {date_label} 環境部異動彙整（共 {len(items)} 項｜{critical_count} 項重大）"


def build_plain_text(items: list[dict[str, Any]], health: dict[str, Any], date_label: str) -> str:
    sorted_items = sort_items(items)
    critical_count = sum(1 for it in sorted_items if str(it.get("severity", "")).upper() == "CRITICAL")
    systems = sorted({str(it.get("target_id", "")) for it in sorted_items if it.get("target_id")})
    lines = [
        f"環策晧脈 · 環境情報雷達日報（{date_label} UTC+8）",
        f"今日異動總數：{len(sorted_items)} 項｜重大（CRITICAL）：{critical_count} 項｜受影響系統數：{len(systems)}",
        "",
    ]
    for idx, ev in enumerate(sorted_items, 1):
        lines.append(f"{idx}. [{ev.get('severity', 'INFO')}] {ev.get('agency', '')} · {ev.get('system_name', '')}")
        lines.append(f"   標題：{ev.get('title', '')}")
        lines.append(f"   摘要：{ev.get('summary_zh', '')}")
        for row in (ev.get("diff_rows") or [])[:5]:
            lines.append(f"   - {row.get('name', '')}｜{row.get('field', '')}：{row.get('old_value', '')} → {row.get('new_value', '')}")
        lines.append(f"   官方來源：{ev.get('official_url', '')}")
        lines.append("")

    targets_health = (health.get("targets") or {})
    unhealthy = [f"{tid}: {info.get('last_error', '異常')}" for tid, info in targets_health.items() if info.get("status") == "TRANSIENT_FAILURE"]
    if unhealthy:
        lines.append("暫時異常備註（未觸發誤報）：")
        for u in unhealthy:
            lines.append(f"- {u}")
        lines.append("")

    lines.append(f"前往環策晧脈雷達頁檢視完整明細：{SITE_RADAR_URL}")
    lines.append("本通知由環策晧脈環境情報雷達免費自動化管線（$0/月）寄出。")
    return "\n".join(lines)


def build_html_email(items: list[dict[str, Any]], health: dict[str, Any], date_label: str) -> str:
    sorted_items = sort_items(items)
    critical_count = sum(1 for it in sorted_items if str(it.get("severity", "")).upper() == "CRITICAL")
    affected_systems = len({str(it.get("target_id", "")) for it in sorted_items if it.get("target_id")})
    targets_health = health.get("targets") or {}
    total_checked = len(targets_health)
    healthy_count = sum(1 for info in targets_health.values() if info.get("status") in {"OK", "BOOTSTRAP", "UNCHANGED", "CHANGED"})
    unhealthy_list = [
        (tid, info.get("last_error", "暫時異常"))
        for tid, info in targets_health.items()
        if info.get("status") == "TRANSIENT_FAILURE"
    ]

    cards_html: list[str] = []
    for ev in sorted_items:
        sev = str(ev.get("severity", "INFO")).upper()
        fg, bg = SEVERITY_COLORS.get(sev, SEVERITY_COLORS["INFO"])
        diff_rows = ev.get("diff_rows") or []
        diff_table_html = ""
        if diff_rows:
            trs = "".join(
                f"<tr>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#111827;'>{html.escape(str(r.get('name', '')))}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#4b5563;'>{html.escape(str(r.get('change_type', '')))}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#0f4c3a;font-family:monospace;'>"
                f"{html.escape(str(r.get('old_value', '')))} → {html.escape(str(r.get('new_value', '')))}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#6b7280;'>{html.escape(str(r.get('field', '')))}</td>"
                f"</tr>"
                for r in diff_rows[:10]
            )
            diff_table_html = (
                "<table width='100%' cellpadding='0' cellspacing='0' style='border-collapse:collapse;margin-top:10px;border:1px solid #e5e7eb;'>"
                "<thead><tr style='background:#f8f9f7;'>"
                "<th align='left' style='padding:6px 8px;font-size:11px;color:#374151;border-bottom:1px solid #d1d5db;'>項目名稱</th>"
                "<th align='left' style='padding:6px 8px;font-size:11px;color:#374151;border-bottom:1px solid #d1d5db;'>異動類型</th>"
                "<th align='left' style='padding:6px 8px;font-size:11px;color:#374151;border-bottom:1px solid #d1d5db;'>舊值 → 新值</th>"
                "<th align='left' style='padding:6px 8px;font-size:11px;color:#374151;border-bottom:1px solid #d1d5db;'>欄位／單位</th>"
                f"</tr></thead><tbody>{trs}</tbody></table>"
            )

        tags_html = "".join(
            f"<span style='display:inline-block;margin:2px 4px 2px 0;padding:2px 8px;border-radius:999px;background:#eef2f1;color:#0f4c3a;font-size:11px;'>{html.escape(str(t))}</span>"
            for t in (ev.get("impact_targets") or [])
        )
        actions_html = "".join(
            f"<li style='margin:2px 0;font-size:12px;color:#374151;'>{html.escape(str(a))}</li>"
            for a in (ev.get("recommended_actions") or [])
        )
        official_url = html.escape(str(ev.get("official_url", SITE_RADAR_URL)))

        cards_html.append(
            "<div style='background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:16px;margin-bottom:14px;'>"
            "<div style='margin-bottom:8px;'>"
            f"<span style='display:inline-block;padding:2px 8px;border-radius:999px;background:{bg};color:{fg};font-size:11px;font-weight:700;margin-right:8px;'>{html.escape(sev)}</span>"
            f"<span style='font-size:12px;color:#6b7280;'>{html.escape(str(ev.get('detected_at', ''))[:10])} · {html.escape(str(ev.get('agency', '')))} · {html.escape(str(ev.get('system_name', '')))}</span>"
            "</div>"
            f"<h3 style='margin:4px 0 8px;font-size:16px;color:#0f4c3a;'>{html.escape(str(ev.get('title', '')))}</h3>"
            f"<p style='margin:0 0 8px;font-size:13px;line-height:1.6;color:#1f2937;'>{html.escape(str(ev.get('summary_zh', '')))}</p>"
            f"{diff_table_html}"
            f"{f'<div style=\"margin-top:10px;\"><strong style=\"font-size:11px;color:#4b5563;\">影響對象：</strong>{tags_html}</div>' if tags_html else ''}"
            f"{f'<div style=\"margin-top:8px;\"><strong style=\"font-size:11px;color:#4b5563;\">建議關注事項：</strong><ul style=\"margin:4px 0 0 18px;padding:0;\">{actions_html}</ul></div>' if actions_html else ''}"
            "<div style='margin-top:12px;'>"
            f"<a href='{official_url}' style='display:inline-block;padding:6px 12px;border-radius:6px;background:#0f4c3a;color:#ffffff;text-decoration:none;font-size:12px;font-weight:600;margin-right:8px;'>前往官方來源</a>"
            f"<a href='{SITE_RADAR_URL}' style='display:inline-block;padding:6px 12px;border-radius:6px;border:1px solid #0f4c3a;color:#0f4c3a;text-decoration:none;font-size:12px;font-weight:600;'>前往環策晧脈雷達頁檢視完整明細</a>"
            "</div></div>"
        )

    unhealthy_note = ""
    if unhealthy_list:
        ul = "".join(f"<li><code>{html.escape(tid)}</code>：{html.escape(msg)}</li>" for tid, msg in unhealthy_list)
        unhealthy_note = (
            "<div style='margin-top:14px;padding:10px 12px;background:#fef3c7;border:1px solid #fcd34d;border-radius:8px;font-size:12px;color:#92400e;'>"
            f"<strong>巡查暫時異常備註（已套用防誤報保護）：</strong><ul style='margin:4px 0 0 18px;padding:0;'>{ul}</ul></div>"
        )

    health_summary = f"{healthy_count}/{total_checked} 正常" if total_checked else "待首次巡查"
    return (
        "<!doctype html><html lang='zh-Hant'><head><meta charset='UTF-8'></head>"
        "<body style='margin:0;padding:0;background:#f4f6f4;font-family:system-ui,-apple-system,\"Microsoft JhengHei\",sans-serif;'>"
        "<div style='max-width:680px;margin:0 auto;padding:20px;'>"
        "<div style='background:linear-gradient(135deg,#0f4c3a,#082e23);color:#ffffff;padding:20px 24px;border-radius:14px 14px 0 0;'>"
        "<div style='font-size:12px;letter-spacing:0.12em;color:#6ee7b7;font-weight:700;'>HAO POLICY INTELLIGENCE · RADAR</div>"
        "<h1 style='margin:6px 0 2px;font-size:22px;'>環策晧脈 · 環境情報雷達日報</h1>"
        f"<div style='font-size:12px;color:#d1fae5;'>基準日期：{html.escape(date_label)}（UTC+8）</div></div>"
        "<div style='background:#ffffff;border-bottom:1px solid #e5e7eb;padding:14px 20px;'>"
        "<table width='100%' cellpadding='0' cellspacing='0'><tr>"
        f"<td align='center'><div style='font-size:11px;color:#6b7280;'>今日異動總數</div><div style='font-size:20px;font-weight:700;color:#0f4c3a;'>{len(sorted_items)}</div></td>"
        f"<td align='center'><div style='font-size:11px;color:#6b7280;'>重大 (CRITICAL)</div><div style='font-size:20px;font-weight:700;color:#991b1b;'>{critical_count}</div></td>"
        f"<td align='center'><div style='font-size:11px;color:#6b7280;'>受影響系統數</div><div style='font-size:20px;font-weight:700;color:#b45309;'>{affected_systems}</div></td>"
        f"<td align='center'><div style='font-size:11px;color:#6b7280;'>巡查健康狀態</div><div style='font-size:14px;font-weight:700;color:#0f4c3a;'>{html.escape(health_summary)}</div></td>"
        "</tr></table></div>"
        f"<div style='background:#f8f9f7;padding:18px 20px;border-radius:0 0 14px 14px;'>{''.join(cards_html)}{unhealthy_note}"
        "<div style='margin-top:16px;font-size:11px;color:#6b7280;text-align:center;line-height:1.6;'>"
        f"巡查時間：{html.escape(str(health.get('last_scan_at', '—')))}｜本信由環策晧脈環境情報雷達免費自動化管線（$0/月）寄出。"
        "</div></div></div></body></html>"
    )


def send_digest(
    dry_run: bool = False,
    force_digest: bool = False,
    preview_path: Path | None = None,
) -> int:
    pending = load_json(PENDING_PATH, {"updated_at": "", "items": []})
    items: list[dict[str, Any]] = list(pending.get("items") or [])
    health = load_json(HEALTH_PATH, {"last_scan_at": "", "targets": {}})

    if not items and not force_digest:
        print("No radar changes today. Silent exit.")
        return 0

    now = datetime.now(TAIPEI_TZ)
    date_label = now.strftime("%Y/%m/%d")
    if not items and force_digest:
        items = [{
            "event_id": "test-digest",
            "detected_at": now.isoformat(timespec="seconds"),
            "target_id": "SYSTEM-TEST",
            "agency": "環策晧脈",
            "system_name": "環境情報雷達測試",
            "category": "公告",
            "change_type": "TEST",
            "count": 1,
            "title": "雷達晚間 Email 彙整測試信",
            "summary_zh": "此為手動觸發 force_digest 測試信，確認 Gmail SMTP 連線與響應式卡片版面正常。",
            "official_url": SITE_RADAR_URL,
            "diff_rows": [],
            "severity": "INFO",
            "impact_targets": ["系統管理員"],
            "recommended_actions": ["確認信件排版與連結可正常開啟。"],
        }]

    subject = build_subject(items, date_label)
    plain = build_plain_text(items, health, date_label)
    html_body = build_html_email(items, health, date_label)

    if dry_run:
        out_path = preview_path or (RADAR_DIR / "digest_preview.html")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html_body, encoding="utf-8")
        print(f"[DRY-RUN] Subject: {subject}")
        print(f"[DRY-RUN] Preview saved to: {out_path}")
        return 0

    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    email_to_raw = os.environ.get("RADAR_EMAIL_TO", "").strip()
    recipients = [r.strip() for r in email_to_raw.split(",") if r.strip()]

    if not smtp_user or not smtp_pass or not recipients:
        print("[ERROR] Missing SMTP_USER, SMTP_PASS, or RADAR_EMAIL_TO. Keeping pending_digest.json intact.", file=sys.stderr)
        return 1

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"環策晧脈環境情報雷達 <{smtp_user}>"
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    context = ssl.create_default_context()
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=30) as server:
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipients, msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
                server.starttls(context=context)
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipients, msg.as_string())
    except Exception as exc:
        print(f"[ERROR] SMTP send failed: {exc}. Keeping pending_digest.json intact.", file=sys.stderr)
        return 1

    # Clear queue only after SMTP succeeded (do not wipe if force_digest on empty queue)
    if pending.get("items"):
        save_json(PENDING_PATH, {"updated_at": now.isoformat(timespec="seconds"), "items": []})
    print(f"[OK] Digest email sent to {len(recipients)} recipient(s): {subject}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Send evening Email digest for MOENV Policy Pulse Radar.")
    parser.add_argument("--dry-run", action="store_true", help="Render preview HTML without sending SMTP or clearing queue.")
    parser.add_argument("--force-digest", action="store_true", help="Send a test digest even when pending queue is empty.")
    parser.add_argument("--preview-path", type=Path, default=None, help="Optional path for dry-run HTML preview.")
    args = parser.parse_args()
    return send_digest(dry_run=args.dry_run, force_digest=args.force_digest, preview_path=args.preview_path)


if __name__ == "__main__":
    raise SystemExit(main())
