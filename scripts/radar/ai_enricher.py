"""Gemini API Free Tier enricher with deterministic rule-based fallback."""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

GEMINI_MODEL = os.environ.get("RADAR_GEMINI_MODEL", "gemini-2.5-flash-lite")
VALID_SEVERITIES = {"CRITICAL", "HIGH", "MEDIUM", "INFO"}


def _sanitize_hao(text: str) -> str:
    """Ensure traditional character 晧 (U+6667) is used consistently."""
    return (text or "").replace("環策皓脈", "環策晧脈").replace("皓哥", "晧哥").replace("皓脈", "晧脈")


def _extract_json_block(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _call_gemini_rest(prompt: str, api_key: str, timeout: int = 20) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={api_key}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(str(p.get("text") or "") for p in parts)


def enrich_event(event: dict[str, Any]) -> dict[str, Any]:
    """Enrich a single real radar event via Gemini Free Tier, or fallback deterministically."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        event["ai_enriched"] = False
        event["summary_zh"] = _sanitize_hao(event.get("summary_zh", ""))
        return event

    sample_diff = json.dumps(event.get("diff_rows", [])[:6], ensure_ascii=False)
    prompt = (
        "你是「環策晧脈」環境政策情報分析師（品牌字必用日字旁「晧」）。\n"
        "請針對以下官方系統異動事件，輸出嚴格 JSON（不要 Markdown、不要多餘文字）：\n"
        "{\n"
        '  "severity": "CRITICAL | HIGH | MEDIUM | INFO",\n'
        '  "summary_zh": "80字以內繁體中文實務重點摘要",\n'
        '  "impact_targets": ["影響對象1", "影響對象2"],\n'
        '  "recommended_actions": ["具體建議行動1", "具體建議行動2"]\n'
        "}\n\n"
        f"機關：{event.get('agency')}\n"
        f"系統：{event.get('system_name')}\n"
        f"類型：{event.get('change_type')}（筆數：{event.get('count')}）\n"
        f"標題：{event.get('title')}\n"
        f"代表明細：{sample_diff}\n"
    )

    try:
        raw = _call_gemini_rest(prompt, api_key)
        parsed = _extract_json_block(raw)
        if not parsed:
            event["ai_enriched"] = False
            return event
        sev = str(parsed.get("severity") or "").upper().strip()
        if sev in VALID_SEVERITIES:
            event["severity"] = sev
        summary = _sanitize_hao(str(parsed.get("summary_zh") or "").strip())
        if summary:
            event["summary_zh"] = summary[:120]
        targets = parsed.get("impact_targets")
        if isinstance(targets, list) and targets:
            event["impact_targets"] = [_sanitize_hao(str(t).strip()) for t in targets[:5] if str(t).strip()]
        actions = parsed.get("recommended_actions")
        if isinstance(actions, list) and actions:
            event["recommended_actions"] = [_sanitize_hao(str(a).strip()) for a in actions[:3] if str(a).strip()]
        event["ai_enriched"] = True
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        event["ai_enriched"] = False
        event["summary_zh"] = _sanitize_hao(event.get("summary_zh", ""))

    return event


def enrich_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enrich only when events exist (0 API calls when empty)."""
    if not events:
        return []
    return [enrich_event(ev) for ev in events]
