import fs from 'node:fs';
import path from 'node:path';
import type { APIRoute } from 'astro';

interface RadarEvent {
  event_id: string;
  detected_at: string;
  agency?: string;
  system_name?: string;
  severity?: string;
  title: string;
  summary_zh?: string;
  official_url?: string;
}

function escapeXml(str: string): string {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

export const GET: APIRoute = () => {
  const repoRoot = path.resolve(process.cwd(), '..');
  const latestPath = path.join(repoRoot, 'data', 'radar', 'latest.json');
  const siteUrl = 'https://moenv-policy-pulse.pages.dev';

  let events: RadarEvent[] = [];
  let generatedAt = new Date().toUTCString();
  if (fs.existsSync(latestPath)) {
    const data = JSON.parse(fs.readFileSync(latestPath, 'utf-8'));
    events = Array.isArray(data.recent_events) ? data.recent_events : [];
    if (data.generated_at) {
      const dt = new Date(data.generated_at);
      if (!Number.isNaN(dt.getTime())) generatedAt = dt.toUTCString();
    }
  }

  const itemsXml = events
    .slice(0, 30)
    .map((ev) => {
      const dt = new Date(ev.detected_at || generatedAt);
      const pubDate = Number.isNaN(dt.getTime()) ? generatedAt : dt.toUTCString();
      const link = ev.official_url || `${siteUrl}/radar/`;
      const sev = ev.severity || 'INFO';
      const desc = `[${sev}] ${ev.agency ?? ''} · ${ev.system_name ?? ''} — ${ev.summary_zh ?? ''}`;
      return [
        '    <item>',
        `      <title>${escapeXml(ev.title)}</title>`,
        `      <link>${escapeXml(link)}</link>`,
        `      <guid isPermaLink="false">${escapeXml(ev.event_id || link)}</guid>`,
        `      <category>${escapeXml(sev)}</category>`,
        `      <pubDate>${escapeXml(pubDate)}</pubDate>`,
        `      <description>${escapeXml(desc)}</description>`,
        '    </item>',
      ].join('\n');
    })
    .join('\n');

  const xml = `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>環策晧脈 · 環境情報雷達</title>
    <link>${siteUrl}/radar/</link>
    <atom:link href="${siteUrl}/radar/rss.xml" rel="self" type="application/rss+xml" />
    <description>自動巡查環境部碳足跡係數、PCR、GHGRS、碳費專區、TVRO 自願減量與主管法規系統異動情報。</description>
    <language>zh-Hant</language>
    <lastBuildDate>${escapeXml(generatedAt)}</lastBuildDate>
${itemsXml}
  </channel>
</rss>
`;

  return new Response(xml, {
    headers: {
      'Content-Type': 'application/rss+xml; charset=utf-8',
    },
  });
};
