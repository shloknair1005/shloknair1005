#!/usr/bin/env python3
"""
Zero-dependency ETL script for Shlok Nair's GitHub Profile Dashboard.
Extract  -> GitHub GraphQL API (with REST fallback)
Transform -> KPI totals, language mix, and 52-week contribution sparkline
Load     -> data/metrics.json, assets/*.svg, and README.md timestamp

Palette: Midnight Slate + Cyan & Indigo (matches LinkedIn banner)
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

USERNAME = os.environ.get("DASHBOARD_USER", "shloknair1005")
ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "assets"
DATA_DIR = ROOT / "data"
README_PATH = ROOT / "README.md"

# --- Midnight Slate + Cyan & Indigo Palette ---
BG_DARK = "#0B1120"
BG_MID = "#0F172A"
BG_CARD = "#111827"
BG_CARD_ALT = "#131D31"
GOLD = "#38BDF8"          # Primary accent: Electric Cyan
GOLD_LIGHT = "#7DD3FC"    # Highlight accent: Sky Cyan
GOLD_MUTED = "#94A3B8"    # Muted label slate
BRONZE = "#F59E0B"        # Medallion Bronze (warm amber)
SILVER = "#CBD5E1"        # Medallion Silver (cool slate)
INDIGO = "#818CF8"        # Secondary accent: Indigo
IVORY = "#F1F5F9"         # Primary text: crisp white-slate
PARCHMENT = "#CBD5E1"     # Secondary text
MUTED = "#64748B"         # Subtle axis/date labels
BORDER_GOLD = "#1E293B"   # Clean dark slate card border
LINE_SOFT = "#1E293B"     # Subtle dividers

# Harmonized cyan / indigo / slate series colors for language bar
LANG_COLORS = [
    "#38BDF8",  # Sky cyan
    "#818CF8",  # Indigo
    "#22D3EE",  # Bright cyan
    "#6366F1",  # Deep indigo
    "#60A5FA",  # Soft blue
    "#94A3B8",  # Slate
    "#475569",  # Dark slate
]

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    followers { totalCount }
    repositories(privacy: PUBLIC, ownerAffiliations: OWNER, first: 100) {
      totalCount
      nodes {
        name
        stargazerCount
        isArchived
        isFork
        primaryLanguage { name }
      }
    }
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
"""


def get_token() -> str | None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    # Local fallback if running outside Actions with gh CLI authenticated
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def fetch_graphql(token: str) -> dict:
    payload = json.dumps({
        "query": GRAPHQL_QUERY,
        "variables": {"login": USERNAME},
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"{USERNAME}-dashboard-etl",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if "errors" in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data["data"]["user"]


def fetch_rest_fallback(token: str | None) -> dict:
    headers = {"User-Agent": f"{USERNAME}-dashboard-etl", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def get_json(url: str):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    user = get_json(f"https://api.github.com/users/{USERNAME}")
    repos = get_json(f"https://api.github.com/users/{USERNAME}/repos?per_page=100&type=owner")
    nodes = [
        {
            "name": r.get("name"),
            "stargazerCount": r.get("stargazers_count", 0),
            "isArchived": r.get("archived", False),
            "isFork": r.get("fork", False),
            "primaryLanguage": {"name": r["language"]} if r.get("language") else None,
        }
        for r in repos
    ]
    return {
        "followers": {"totalCount": user.get("followers", 0)},
        "repositories": {"totalCount": user.get("public_repos", len(nodes)), "nodes": nodes},
        "contributionsCollection": None,
    }


def extract_metrics() -> dict:
    token = get_token()
    raw = None
    source = "graphql"
    if token:
        try:
            raw = fetch_graphql(token)
        except Exception as exc:
            print(f"[WARN] GraphQL failed ({exc}); falling back to REST API.")
    if raw is None:
        source = "rest"
        raw = fetch_rest_fallback(token)

    repos = raw["repositories"]["nodes"]
    owned_active = [r for r in repos if not r.get("isFork")]
    public_count = raw["repositories"]["totalCount"]
    total_stars = sum(r.get("stargazerCount", 0) for r in owned_active)
    followers = raw["followers"]["totalCount"]

    lang_counts = Counter()
    for r in owned_active:
        lang = r.get("primaryLanguage")
        if lang and lang.get("name"):
            lang_counts[lang["name"]] += 1

    total_lang_repos = sum(lang_counts.values()) or 1
    top_langs = []
    for idx, (name, count) in enumerate(lang_counts.most_common(6)):
        top_langs.append({
            "name": name,
            "count": count,
            "pct": round(count * 100.0 / total_lang_repos, 1),
            "color": LANG_COLORS[idx % len(LANG_COLORS)],
        })
    other_count = sum(c for _, c in lang_counts.most_common()[6:])
    if other_count:
        top_langs.append({
            "name": "Other",
            "count": other_count,
            "pct": round(other_count * 100.0 / total_lang_repos, 1),
            "color": LANG_COLORS[-1],
        })

    weekly_totals: list[dict] = []
    total_contribs = None
    peak_week = 0
    if raw.get("contributionsCollection"):
        cal = raw["contributionsCollection"]["contributionCalendar"]
        total_contribs = cal["totalContributions"]
        for week in cal["weeks"][-32:]:  # last 32 weeks for crisp sparkline density
            days = week["contributionDays"]
            wsum = sum(d["contributionCount"] for d in days)
            label = days[0]["date"] if days else ""
            weekly_totals.append({"date": label, "count": wsum})
            if wsum > peak_week:
                peak_week = wsum
    else:
        # Preserve prior cached sparkline if REST fallback ran without GraphQL token
        cached = DATA_DIR / "metrics.json"
        if cached.exists():
            prev = json.loads(cached.read_text(encoding="utf-8"))
            weekly_totals = prev.get("weekly_contributions", [])
            total_contribs = prev.get("total_contributions")
            peak_week = prev.get("peak_week_contributions", 0)

    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "username": USERNAME,
        "updated_utc": now_utc,
        "source": source,
        "public_repos": public_count,
        "owned_nonfork_repos": len(owned_active),
        "total_stars": total_stars,
        "followers": followers,
        "total_contributions": total_contribs if total_contribs is not None else 0,
        "peak_week_contributions": peak_week,
        "weekly_contributions": weekly_totals,
        "languages": top_langs,
        "cgpa": "9.91",
        "papers_published": 1,
    }


def esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def render_header_svg(metrics: dict) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="960" height="196" viewBox="0 0 960 196" role="img" aria-label="Shlok Nair — Data Engineering, AI/ML and Applied Research">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#090F1D"/>
      <stop offset="55%" stop-color="{BG_MID}"/>
      <stop offset="100%" stop-color="#172036"/>
    </linearGradient>
    <linearGradient id="goldLine" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{GOLD}" stop-opacity="0"/>
      <stop offset="28%" stop-color="{GOLD}" stop-opacity="0.85"/>
      <stop offset="72%" stop-color="{INDIGO}" stop-opacity="0.9"/>
      <stop offset="100%" stop-color="{INDIGO}" stop-opacity="0"/>
    </linearGradient>
    <linearGradient id="goldText" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#FFFFFF"/>
      <stop offset="55%" stop-color="{GOLD_LIGHT}"/>
      <stop offset="100%" stop-color="{INDIGO}"/>
    </linearGradient>
    <radialGradient id="glow" cx="84%" cy="35%" r="48%">
      <stop offset="0%" stop-color="{GOLD}" stop-opacity="0.14"/>
      <stop offset="100%" stop-color="{INDIGO}" stop-opacity="0"/>
    </radialGradient>
    <pattern id="grid" width="32" height="32" patternUnits="userSpaceOnUse">
      <path d="M 32 0 L 0 0 0 32" fill="none" stroke="{GOLD}" stroke-opacity="0.06" stroke-width="0.75"/>
    </pattern>
  </defs>

  <rect x="0.75" y="0.75" width="958.5" height="194.5" rx="14" fill="url(#bg)" stroke="{BORDER_GOLD}" stroke-width="1.2"/>
  <rect x="1" y="1" width="958" height="194" rx="14" fill="url(#grid)"/>
  <rect x="1" y="1" width="958" height="194" rx="14" fill="url(#glow)"/>

  <!-- Subtle top & bottom ornamental gold rules (Oscars / Game Awards feel) -->
  <rect x="36" y="1" width="888" height="2" fill="url(#goldLine)"/>
  <rect x="36" y="193" width="888" height="2" fill="url(#goldLine)"/>

  <!-- Subtle node/pipeline motif on right (matches LinkedIn banner) -->
  <g transform="translate(700, 18)" stroke-width="1.3" fill="none">
    <path d="M 0 60 L 65 60 L 95 30 L 220 30" stroke="{GOLD}" stroke-opacity="0.32"/>
    <path d="M 20 96 L 88 96 L 118 68 L 235 68" stroke="{INDIGO}" stroke-opacity="0.35"/>
    <path d="M 10 132 L 78 132 L 108 104 L 225 104" stroke="{GOLD}" stroke-opacity="0.22"/>
    <circle cx="65" cy="60" r="3.5" fill="{GOLD}" fill-opacity="0.8"/>
    <circle cx="145" cy="30" r="3" fill="{GOLD_LIGHT}" fill-opacity="0.9"/>
    <circle cx="88" cy="96" r="3.5" fill="{INDIGO}" fill-opacity="0.85"/>
    <circle cx="168" cy="68" r="4" fill="{GOLD}" fill-opacity="0.85"/>
    <circle cx="108" cy="104" r="3" fill="{INDIGO}" fill-opacity="0.7"/>
  </g>

  <!-- Live Pipeline Pill -->
  <g transform="translate(44, 34)">
    <rect width="198" height="24" rx="12" fill="#0F1D32" stroke="{GOLD}" stroke-opacity="0.55" stroke-width="0.9"/>
    <circle cx="15" cy="12" r="4" fill="#34D399">
      <animate attributeName="opacity" values="1;0.35;1" dur="2.4s" repeatCount="indefinite"/>
    </circle>
    <text x="27" y="16" font-family="Segoe UI, Inter, -apple-system, Arial, sans-serif" font-size="10.5" font-weight="600" letter-spacing="1.4" fill="{GOLD_LIGHT}">PIPELINE STATUS: LIVE</text>
  </g>

  <!-- Eyebrow -->
  <text x="258" y="50" font-family="Segoe UI, Inter, -apple-system, Arial, sans-serif" font-size="11" font-weight="500" letter-spacing="1.8" fill="{GOLD_MUTED}">TELEMETRY EDITION · {esc(metrics["username"].upper())}</text>

  <!-- Name -->
  <text x="44" y="110" font-family="Georgia, 'Times New Roman', serif" font-size="48" font-weight="700" letter-spacing="1.5" fill="url(#goldText)">SHLOK NAIR</text>

  <!-- Role Tagline -->
  <text x="44" y="141" font-family="Segoe UI, Inter, -apple-system, Arial, sans-serif" font-size="14.5" font-weight="600" letter-spacing="3.2" fill="{IVORY}">DATA ENGINEERING  ·  AI/ML  ·  APPLIED RESEARCH</text>

  <!-- Subtitle -->
  <text x="44" y="166" font-family="Segoe UI, Inter, -apple-system, Arial, sans-serif" font-size="12.5" font-weight="400" fill="{PARCHMENT}">AI/ML Developer Intern @ DataAstraa   |   Mumbai, India   |   BSc Data Science ({esc(metrics["cgpa"])} CGPA)</text>
</svg>
'''


def render_kpi_dashboard_svg(metrics: dict) -> str:
    # Top 4 KPI cards
    cards = [
        ("PUBLIC REPOSITORIES", str(metrics["public_repos"]), f"{metrics['owned_nonfork_repos']} owned · {metrics['total_stars']} stars"),
        ("CONTRIBUTIONS (12M)", f"{metrics['total_contributions']:,}", f"Peak week: {metrics['peak_week_contributions']} commits"),
        ("PUBLISHED RESEARCH", str(metrics["papers_published"]), "Zenodo · Best Paper Award"),
        ("ACADEMIC CGPA", f"{metrics['cgpa']} / 10", "BSc Data Science · Mumbai"),
    ]

    card_svgs = []
    card_w = 216
    gap = 16
    start_x = 24
    for i, (label, val, sub) in enumerate(cards):
        x = start_x + i * (card_w + gap)
        card_svgs.append(f'''
    <g transform="translate({x}, 22)">
      <rect width="{card_w}" height="88" rx="10" fill="{BG_CARD}" stroke="{BORDER_GOLD}" stroke-width="1"/>
      <rect x="16" y="0" width="52" height="2" rx="1" fill="{GOLD}"/>
      <text x="16" y="26" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="9.5" font-weight="700" letter-spacing="1.4" fill="{GOLD_MUTED}">{esc(label)}</text>
      <text x="16" y="59" font-family="Georgia, 'Times New Roman', serif" font-size="29" font-weight="700" fill="{IVORY}">{esc(val)}</text>
      <text x="16" y="77" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" fill="{PARCHMENT}">{esc(sub)}</text>
    </g>''')

    # Bottom Sparkline Panel (32-week contribution trend)
    weeks = metrics.get("weekly_contributions") or []
    chart_x, chart_y, chart_w, chart_h = 46, 166, 868, 66
    if not weeks:
        spark_markup = f'<text x="480" y="205" text-anchor="middle" font-family="Segoe UI, Arial, sans-serif" font-size="12" fill="{MUTED}">Contribution calendar updates daily via GitHub Actions.</text>'
        start_lbl, end_lbl = "", ""
    else:
        max_c = max((w["count"] for w in weeks), default=1) or 1
        n = len(weeks)
        step = chart_w / max(n - 1, 1)
        pts = []
        bar_w = max(8, min(18, step * 0.52))
        bars = []
        for idx, w in enumerate(weeks):
            cx = chart_x + idx * step
            ratio = w["count"] / max_c
            cy = chart_y + chart_h - ratio * (chart_h - 6)
            pts.append((cx, cy))
            bh = max(2, ratio * (chart_h - 6))
            bars.append(
                f'<rect x="{cx - bar_w / 2:.1f}" y="{chart_y + chart_h - bh:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="2" fill="{GOLD}" fill-opacity="0.18"/>'
            )

        line_d = " ".join(
            (f"M {x:.1f} {y:.1f}" if idx == 0 else f"L {x:.1f} {y:.1f}")
            for idx, (x, y) in enumerate(pts)
        )
        area_d = f"{line_d} L {pts[-1][0]:.1f} {chart_y + chart_h:.1f} L {pts[0][0]:.1f} {chart_y + chart_h:.1f} Z"

        dots = []
        for idx, (x, y) in enumerate(pts):
            w_cnt = weeks[idx]["count"]
            if idx == n - 1 or w_cnt == max_c:
                dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{GOLD_LIGHT}" stroke="{BG_CARD}" stroke-width="1.5"/>')

        start_lbl = weeks[0]["date"]
        end_lbl = weeks[-1]["date"]
        spark_markup = "\n".join([
            f'<line x1="{chart_x}" y1="{chart_y + chart_h}" x2="{chart_x + chart_w}" y2="{chart_y + chart_h}" stroke="{LINE_SOFT}" stroke-width="1"/>',
            f'<line x1="{chart_x}" y1="{chart_y + chart_h / 2:.1f}" x2="{chart_x + chart_w}" y2="{chart_y + chart_h / 2:.1f}" stroke="{LINE_SOFT}" stroke-dasharray="3 4" stroke-width="0.9"/>',
            "".join(bars),
            f'<path d="{area_d}" fill="url(#sparkArea)"/>',
            f'<path d="{line_d}" fill="none" stroke="url(#sparkStroke)" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>',
            "".join(dots),
        ])

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="960" height="270" viewBox="0 0 960 270" role="img" aria-label="KPI Dashboard and Contribution Activity Sparkline">
  <defs>
    <linearGradient id="panelBg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{BG_DARK}"/>
      <stop offset="100%" stop-color="#0E1729"/>
    </linearGradient>
    <linearGradient id="sparkArea" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="{GOLD}" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="{INDIGO}" stop-opacity="0.01"/>
    </linearGradient>
    <linearGradient id="sparkStroke" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{INDIGO}"/>
      <stop offset="55%" stop-color="{GOLD}"/>
      <stop offset="100%" stop-color="{GOLD_LIGHT}"/>
    </linearGradient>
  </defs>

  <rect x="0.75" y="0.75" width="958.5" height="268.5" rx="14" fill="url(#panelBg)" stroke="{BORDER_GOLD}" stroke-width="1.2"/>
  {"".join(card_svgs)}

  <!-- Sparkline container -->
  <rect x="24" y="128" width="912" height="122" rx="10" fill="{BG_CARD}" stroke="{BORDER_GOLD}" stroke-width="1"/>
  <text x="46" y="152" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" font-weight="700" letter-spacing="1.6" fill="{GOLD_LIGHT}">CONTRIBUTION ACTIVITY TREND</text>
  <text x="278" y="152" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" fill="{MUTED}">·  32-Week Weekly Cadence</text>
  <text x="914" y="152" text-anchor="end" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" font-weight="600" fill="{GOLD_MUTED}">PEAK: {metrics["peak_week_contributions"]} / WK</text>

  {spark_markup}

  <text x="46" y="244" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="9.5" fill="{MUTED}">{esc(start_lbl)}</text>
  <text x="914" y="244" text-anchor="end" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="9.5" fill="{GOLD_MUTED}">{esc(end_lbl)}</text>
</svg>
'''


def render_medallion_svg() -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="960" height="236" viewBox="0 0 960 236" role="img" aria-label="Medallion Architecture Pipeline — Bronze to Silver to Gold">
  <defs>
    <linearGradient id="mBg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{BG_DARK}"/>
      <stop offset="100%" stop-color="#0F182B"/>
    </linearGradient>
    <marker id="arrowGold" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 0 1 L 10 5 L 0 9 z" fill="{GOLD}"/>
    </marker>
  </defs>

  <rect x="0.75" y="0.75" width="958.5" height="234.5" rx="14" fill="url(#mBg)" stroke="{BORDER_GOLD}" stroke-width="1.2"/>

  <!-- Section Title -->
  <text x="32" y="34" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" font-weight="700" letter-spacing="2" fill="{GOLD_LIGHT}">ARCHITECTURE OF MY WORK</text>
  <text x="234" y="34" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" fill="{MUTED}">·  Medallion Data &amp; AI Pipeline</text>
  <line x1="32" y1="46" x2="928" y2="46" stroke="{LINE_SOFT}" stroke-width="1"/>

  <!-- BRONZE -->
  <g transform="translate(32, 64)">
    <rect width="262" height="146" rx="10" fill="{BG_CARD}" stroke="{BRONZE}" stroke-opacity="0.7" stroke-width="1.2"/>
    <rect width="262" height="32" rx="10" fill="#1F1912"/>
    <rect y="20" width="262" height="12" fill="#1F1912"/>
    <circle cx="20" cy="16" r="5" fill="{BRONZE}"/>
    <text x="34" y="20" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11" font-weight="700" letter-spacing="1.6" fill="{BRONZE}">BRONZE  ·  INGEST</text>

    <text x="20" y="58" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="12.5" font-weight="600" fill="{IVORY}">Raw Signals &amp; Foundations</text>
    <text x="20" y="82" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• SQL, MySQL, SSMS &amp; Logs</text>
    <text x="20" y="102" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• Python, PyTorch &amp; Scikit-learn</text>
    <text x="20" y="122" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• Research Papers &amp; API Specs</text>
  </g>

  <!-- Arrow 1 -->
  <line x1="298" y1="137" x2="342" y2="137" stroke="{GOLD}" stroke-width="1.8" marker-end="url(#arrowGold)"/>

  <!-- SILVER -->
  <g transform="translate(349, 64)">
    <rect width="262" height="146" rx="10" fill="{BG_CARD}" stroke="{SILVER}" stroke-opacity="0.7" stroke-width="1.2"/>
    <rect width="262" height="32" rx="10" fill="#1A2232"/>
    <rect y="20" width="262" height="12" fill="#1A2232"/>
    <circle cx="20" cy="16" r="5" fill="{SILVER}"/>
    <text x="34" y="20" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11" font-weight="700" letter-spacing="1.6" fill="{SILVER}">SILVER  ·  SYSTEMS</text>

    <text x="20" y="58" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="12.5" font-weight="600" fill="{IVORY}">Orchestration &amp; Engines</text>
    <text x="20" y="82" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• ETL Engine Suite (DataAstraa)</text>
    <text x="20" y="102" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• Autumn (LangGraph + FastAPI)</text>
    <text x="20" y="122" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{PARCHMENT}">• Hades-Production &amp; Vectorless-RAG</text>
  </g>

  <!-- Arrow 2 -->
  <line x1="615" y1="137" x2="659" y2="137" stroke="{GOLD}" stroke-width="1.8" marker-end="url(#arrowGold)"/>

  <!-- GOLD -->
  <g transform="translate(666, 64)">
    <rect width="262" height="146" rx="10" fill="{BG_CARD_ALT}" stroke="{GOLD_LIGHT}" stroke-opacity="0.9" stroke-width="1.4"/>
    <rect width="262" height="32" rx="10" fill="#0F2538"/>
    <rect y="20" width="262" height="12" fill="#0F2538"/>
    <circle cx="20" cy="16" r="5" fill="{GOLD_LIGHT}"/>
    <text x="34" y="20" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11" font-weight="700" letter-spacing="1.6" fill="{GOLD_LIGHT}">GOLD  ·  IMPACT</text>

    <text x="20" y="58" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="12.5" font-weight="600" fill="{GOLD_LIGHT}">Shipped Outcomes &amp; Signal</text>
    <text x="20" y="82" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{IVORY}">• Production Data &amp; Caching Pipelines</text>
    <text x="20" y="102" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{IVORY}">• Cost-Efficient Agentic Workflows</text>
    <text x="20" y="122" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" fill="{IVORY}">• Zenodo Paper · Best Paper Award</text>
  </g>
</svg>
'''


def render_language_mix_svg(metrics: dict) -> str:
    langs = metrics.get("languages") or []
    bar_x, bar_y, bar_w, bar_h = 32, 62, 896, 16
    segments = []
    cur_x = bar_x
    total_pct = sum(l["pct"] for l in langs) or 100.0
    for idx, lang in enumerate(langs):
        w = bar_w * (lang["pct"] / total_pct)
        if idx == len(langs) - 1:
            w = (bar_x + bar_w) - cur_x
        segments.append(
            f'<rect x="{cur_x:.2f}" y="{bar_y}" width="{max(w - 2, 2):.2f}" height="{bar_h}" rx="3" fill="{lang["color"]}"/>'
        )
        cur_x += w

    legend_items = []
    per_row = 4
    col_w = 224
    for idx, lang in enumerate(langs):
        row = idx // per_row
        col = idx % per_row
        lx = 32 + col * col_w
        ly = 104 + row * 24
        legend_items.append(f'''
    <g transform="translate({lx}, {ly})">
      <rect x="0" y="-8" width="10" height="10" rx="2" fill="{lang["color"]}"/>
      <text x="18" y="1" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11.5" font-weight="600" fill="{IVORY}">{esc(lang["name"])}</text>
      <text x="18" y="1" dx="148" text-anchor="end" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="11" fill="{GOLD_MUTED}">{lang["pct"]:.1f}%  ({lang["count"]})</text>
    </g>''')

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="960" height="156" viewBox="0 0 960 156" role="img" aria-label="Repository Language Breakdown">
  <defs>
    <linearGradient id="lBg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{BG_DARK}"/>
      <stop offset="100%" stop-color="#0F182B"/>
    </linearGradient>
  </defs>

  <rect x="0.75" y="0.75" width="958.5" height="154.5" rx="14" fill="url(#lBg)" stroke="{BORDER_GOLD}" stroke-width="1.2"/>
  <text x="32" y="34" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" font-weight="700" letter-spacing="2" fill="{GOLD_LIGHT}">REPOSITORY LANGUAGE MIX</text>
  <text x="234" y="34" font-family="Segoe UI, Inter, Arial, sans-serif" font-size="10.5" fill="{MUTED}">·  Primary Language Across Owned Public Repos</text>
  <line x1="32" y1="46" x2="928" y2="46" stroke="{LINE_SOFT}" stroke-width="1"/>

  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="4" fill="{LINE_SOFT}"/>
  {"".join(segments)}
  {"".join(legend_items)}
</svg>
'''


def update_readme_timestamp(updated_utc: str) -> None:
    if not README_PATH.exists():
        return
    text = README_PATH.read_text(encoding="utf-8")
    marker_re = re.compile(r"<!-- LAST_ETL_RUN_START -->.*?<!-- LAST_ETL_RUN_END -->", re.DOTALL)
    replacement = f"<!-- LAST_ETL_RUN_START --><code>{updated_utc}</code><!-- LAST_ETL_RUN_END -->"
    if marker_re.search(text):
        new_text = marker_re.sub(replacement, text)
        if new_text != text:
            README_PATH.write_text(new_text, encoding="utf-8")


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    metrics = extract_metrics()
    (DATA_DIR / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    (ASSETS_DIR / "header.svg").write_text(render_header_svg(metrics), encoding="utf-8")
    (ASSETS_DIR / "kpi-dashboard.svg").write_text(render_kpi_dashboard_svg(metrics), encoding="utf-8")
    (ASSETS_DIR / "medallion-flow.svg").write_text(render_medallion_svg(), encoding="utf-8")
    (ASSETS_DIR / "language-mix.svg").write_text(render_language_mix_svg(metrics), encoding="utf-8")
    update_readme_timestamp(metrics["updated_utc"])

    print(
        f"[OK] Built dashboard ({metrics['source']}) -> "
        f"{metrics['public_repos']} public repos, "
        f"{metrics['total_contributions']} contributions (12m), "
        f"peak week {metrics['peak_week_contributions']}, "
        f"{len(metrics['languages'])} language groups."
    )


if __name__ == "__main__":
    main()
