#!/usr/bin/env python3
"""
Investigación monográfica de tokens SPOT (Binance + fuentes públicas).

Selecciona N tokens al azar listados en Binance Spot, agrega datos de mercado,
comunidad, desarrollo, antecedentes y controversias desde fuentes públicas
(CoinGecko, Wikipedia, DuckDuckGo Instant Answer / HTML ligero), y genera:

  - Informe Markdown extenso
  - Hoja de evaluación / scorecard de inversión
  - Tablas comparativas
  - Gráficos PNG (matplotlib)

Uso:
  python token_monograph.py
  python token_monograph.py --count 10 --seed 42 --out reports
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import random
import re
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlencode

import aiohttp

try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:  # pragma: no cover
    plt = None

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

BINANCE_EXCHANGE_INFO = "https://api.binance.com/api/v3/exchangeInfo"
BINANCE_TICKER_24H = "https://api.binance.com/api/v3/ticker/24hr"
CG_BASE = "https://api.coingecko.com/api/v3"
WIKI_API = "https://en.wikipedia.org/w/api.php"
DDG_HTML = "https://html.duckduckgo.com/html/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; TokenMonograph/1.0; "
        "+https://github.com/CuevazaArt/monitor_notificador_avanzado)"
    ),
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
}

STABLE_BASES = {
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDP", "USD1", "EUR", "AEUR",
}
QUOTE_PREF = ("USDT", "USDC", "BTC", "ETH", "BNB")

# Palabras clave para detectar controversia / crítica en snippets
CONTROVERSY_HINTS = (
    "scam", "hack", "exploit", "lawsuit", "sec ", "fraud", "rug", "controversy",
    "criticism", "ban", "sanction", "ponzi", "collapse", "insolvent", "fine",
    "investigation", "delist", "wash trading", "manipulation", "exit scam",
    "estafa", "hackeo", "demanda", "multa", "controversia", "crítica",
)


# ---------------------------------------------------------------------------
# Modelos
# ---------------------------------------------------------------------------

@dataclass
class ScoreBreakdown:
    market: float = 0.0
    liquidity: float = 0.0
    community: float = 0.0
    development: float = 0.0
    fundamentals: float = 0.0
    risk_penalty: float = 0.0

    @property
    def total(self) -> float:
        raw = (
            self.market
            + self.liquidity
            + self.community
            + self.development
            + self.fundamentals
            - self.risk_penalty
        )
        return round(max(0.0, min(100.0, raw)), 1)


@dataclass
class TokenDossier:
    symbol: str
    pair: str
    name: str = ""
    coingecko_id: str = ""
    description: str = ""
    categories: list[str] = field(default_factory=list)
    homepage: list[str] = field(default_factory=list)
    whitepaper: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    twitter: str = ""
    telegram: str = ""
    reddit: str = ""
    genesis_date: str = ""
    market_cap_rank: int | None = None
    price_usd: float | None = None
    market_cap: float | None = None
    fdv: float | None = None
    volume_24h: float | None = None
    change_24h: float | None = None
    change_7d: float | None = None
    change_30d: float | None = None
    ath: float | None = None
    ath_change_pct: float | None = None
    atl: float | None = None
    circulating: float | None = None
    total_supply: float | None = None
    max_supply: float | None = None
    binance_quote_volume: float | None = None
    binance_price_change_pct: float | None = None
    community: dict[str, Any] = field(default_factory=dict)
    developer: dict[str, Any] = field(default_factory=dict)
    team_notes: list[str] = field(default_factory=list)
    antecedents: list[str] = field(default_factory=list)
    controversies: list[str] = field(default_factory=list)
    criticisms: list[str] = field(default_factory=list)
    social_signals: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    score: ScoreBreakdown = field(default_factory=ScoreBreakdown)
    recommendation: str = ""
    thesis: str = ""
    risks: list[str] = field(default_factory=list)
    chart_path: str = ""
    price_series: list[float] = field(default_factory=list)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

async def fetch_json(
    session: aiohttp.ClientSession,
    url: str,
    params: dict | None = None,
    retries: int = 3,
    sleep_s: float = 1.2,
) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            async with session.get(url, params=params, headers=HEADERS, timeout=25) as resp:
                if resp.status == 429:
                    await asyncio.sleep(sleep_s * (attempt + 2))
                    continue
                if resp.status >= 400:
                    text = await resp.text()
                    raise aiohttp.ClientResponseError(
                        resp.request_info,
                        resp.history,
                        status=resp.status,
                        message=text[:200],
                    )
                return await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            await asyncio.sleep(sleep_s * (attempt + 1))
    raise RuntimeError(f"Fallo GET {url}: {last_err}")


async def fetch_text(
    session: aiohttp.ClientSession,
    url: str,
    params: dict | None = None,
    retries: int = 2,
) -> str:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            async with session.get(url, params=params, headers=HEADERS, timeout=25) as resp:
                if resp.status == 429:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return await resp.text()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            await asyncio.sleep(1.0 * (attempt + 1))
    return f""


def strip_html(text: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def fmt_usd(n: float | None) -> str:
    if n is None:
        return "N/D"
    abs_n = abs(n)
    if abs_n >= 1_000_000_000:
        return f"${n/1_000_000_000:.2f}B"
    if abs_n >= 1_000_000:
        return f"${n/1_000_000:.2f}M"
    if abs_n >= 1_000:
        return f"${n/1_000:.2f}K"
    if abs_n >= 1:
        return f"${n:.4f}"
    return f"${n:.8f}"


def fmt_pct(n: float | None) -> str:
    if n is None:
        return "N/D"
    return f"{n:+.2f}%"


def clamp(n: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, n))


# ---------------------------------------------------------------------------
# Selección de tokens Binance Spot
# ---------------------------------------------------------------------------

async def list_binance_spot_bases(session: aiohttp.ClientSession) -> list[dict]:
    info = await fetch_json(session, BINANCE_EXCHANGE_INFO)
    tickers = await fetch_json(session, BINANCE_TICKER_24H)
    vol_map = {
        t["symbol"]: float(t.get("quoteVolume") or 0)
        for t in tickers
        if isinstance(t, dict)
    }
    change_map = {
        t["symbol"]: float(t.get("priceChangePercent") or 0)
        for t in tickers
        if isinstance(t, dict)
    }

    best: dict[str, dict] = {}
    for s in info.get("symbols", []):
        if s.get("status") != "TRADING" or s.get("isSpotTradingAllowed") is False:
            continue
        if s.get("quoteAsset") not in QUOTE_PREF:
            continue
        base = s.get("baseAsset", "")
        if not base or base in STABLE_BASES:
            continue
        # Evitar leveraged tokens / synthetics obvios
        if any(x in base for x in ("UP", "DOWN", "BULL", "BEAR")) and base.endswith(
            ("UP", "DOWN")
        ):
            continue
        pair = s["symbol"]
        quote = s["quoteAsset"]
        score = vol_map.get(pair, 0.0)
        # Preferir USDT
        prefer = 1_000_000_000 if quote == "USDT" else 0
        prev = best.get(base)
        if not prev or (score + prefer) > (prev["quote_volume"] + prev["_prefer"]):
            best[base] = {
                "symbol": base,
                "pair": pair,
                "quote": quote,
                "quote_volume": score,
                "change_pct": change_map.get(pair),
                "_prefer": prefer,
            }

    out = []
    for item in best.values():
        item.pop("_prefer", None)
        out.append(item)
    return out


def sample_tokens(universe: list[dict], count: int, seed: int | None) -> list[dict]:
    rng = random.Random(seed)
    # Filtrar polvo extremo: exigir algo de volumen USDT-equivalente
    liquid = [u for u in universe if u.get("quote_volume", 0) >= 50_000]
    pool = liquid if len(liquid) >= count else universe
    if len(pool) <= count:
        return pool
    return rng.sample(pool, count)


# ---------------------------------------------------------------------------
# CoinGecko
# ---------------------------------------------------------------------------

# Overrides para símbolos ambiguos frecuentes en Binance Spot
CG_SYMBOL_OVERRIDES = {
    "XLM": "stellar",
    "RSR": "reserve-rights",
    "CTSI": "cartesi",
    "FIDA": "bonfida",
    "PHA": "pha",
    "ZEN": "zencash",
    "PUNDIX": "pundi-x-2",
}


async def resolve_coingecko_id(
    session: aiohttp.ClientSession,
    symbol: str,
    cache: dict[str, str],
    coins_by_symbol: dict[str, list[str]] | None = None,
) -> str | None:
    sym = symbol.lower()
    if symbol.upper() in CG_SYMBOL_OVERRIDES:
        cache[sym] = CG_SYMBOL_OVERRIDES[symbol.upper()]
        return cache[sym]
    if sym in cache:
        return cache[sym]

    candidates: list[str] = []
    if coins_by_symbol:
        candidates = [c for c in (coins_by_symbol.get(sym) or []) if c]
    if candidates:
        pick = next((c for c in candidates if c == sym), None)
        if not pick:
            pick = next((c for c in candidates if c.startswith(sym)), candidates[0])
        cache[sym] = pick
        return pick

    # search endpoint fallback
    try:
        data = await fetch_json(session, f"{CG_BASE}/search", {"query": symbol})
        coins = data.get("coins") or []
        exact = [c for c in coins if str(c.get("symbol", "")).lower() == sym]
        pick_obj = exact[0] if exact else (coins[0] if coins else None)
        if pick_obj:
            cache[sym] = pick_obj["id"]
            return pick_obj["id"]
    except Exception:
        return None
    return None


async def load_coingecko_symbol_index(session: aiohttp.ClientSession) -> dict[str, list[str]]:
    try:
        lst = await fetch_json(session, f"{CG_BASE}/coins/list")
        by_sym: dict[str, list[str]] = {}
        if isinstance(lst, list):
            for c in lst:
                s = str(c.get("symbol", "")).lower()
                cid = c.get("id")
                if s and cid:
                    by_sym.setdefault(s, []).append(cid)
        return by_sym
    except Exception:
        return {}


async def fetch_coingecko_detail(
    session: aiohttp.ClientSession, cg_id: str
) -> dict:
    params = {
        "localization": "false",
        "tickers": "false",
        "market_data": "true",
        "community_data": "true",
        "developer_data": "true",
        "sparkline": "false",
    }
    return await fetch_json(session, f"{CG_BASE}/coins/{cg_id}", params)


async def fetch_market_chart(
    session: aiohttp.ClientSession, cg_id: str, days: int = 90
) -> list[float]:
    try:
        data = await fetch_json(
            session,
            f"{CG_BASE}/coins/{cg_id}/market_chart",
            {"vs_currency": "usd", "days": str(days)},
        )
        prices = data.get("prices") or []
        return [float(p[1]) for p in prices if len(p) >= 2]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Wikipedia + búsqueda web (controversias / equipo)
# ---------------------------------------------------------------------------

async def wiki_summary(session: aiohttp.ClientSession, query: str) -> tuple[str, list[str]]:
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "format": "json",
        "srlimit": 3,
        "utf8": 1,
    }
    try:
        data = await fetch_json(session, WIKI_API, params)
        hits = (data.get("query") or {}).get("search") or []
        if not hits:
            return "", []
        title = hits[0]["title"]
        sum_params = {
            "action": "query",
            "prop": "extracts",
            "exintro": 1,
            "explaintext": 1,
            "titles": title,
            "format": "json",
        }
        detail = await fetch_json(session, WIKI_API, sum_params)
        pages = (detail.get("query") or {}).get("pages") or {}
        extract = ""
        for page in pages.values():
            extract = (page.get("extract") or "").strip()
            break
        snippets = [strip_html(h.get("snippet", "")) for h in hits]
        source = f"https://en.wikipedia.org/wiki/{quote_plus(title.replace(' ', '_'))}"
        return extract[:1200], [source] + snippets
    except Exception:
        return "", []


async def ddg_snippets(session: aiohttp.ClientSession, query: str, limit: int = 8) -> list[str]:
    """Scraping ligero de resultados DuckDuckGo HTML (sin API key)."""
    try:
        text = await fetch_text(session, DDG_HTML, {"q": query})
        if not text:
            return []
        # Captura títulos/snippets aproximados
        results = re.findall(
            r'class="result__snippet"[^>]*>(.*?)</a>|class="result__a"[^>]*>(.*?)</a>',
            text,
            flags=re.I | re.S,
        )
        out: list[str] = []
        for a, b in results:
            chunk = strip_html(a or b)
            if chunk and chunk not in out:
                out.append(chunk[:280])
            if len(out) >= limit:
                break
        if not out:
            # fallback: cualquier texto con keywords
            plain = strip_html(text)
            sentences = re.split(r"(?<=[.!?])\s+", plain)
            for s in sentences:
                if any(h in s.lower() for h in CONTROVERSY_HINTS) or len(s) > 80:
                    out.append(s[:280])
                if len(out) >= limit:
                    break
        return out
    except Exception:
        return []


def _mentions_subject(text: str, symbol: str, name: str) -> bool:
    low = text.lower()
    sym = (symbol or "").lower()
    nam = (name or "").lower()
    if sym and re.search(rf"\b{re.escape(sym)}\b", low):
        return True
    if nam and len(nam) >= 3 and nam in low:
        return True
    return False


def classify_snippets(
    snippets: list[str], symbol: str = "", name: str = ""
) -> tuple[list[str], list[str], list[str]]:
    """Clasifica snippets; solo marca controversia/crítica si mencionan el token."""
    controversies, criticisms, general = [], [], []
    noise = (
        "lawsuit - the unique case finder",
        "research simplified",
        "crcl news",
        "circle faces backlash",
        ".hack - wikipedia",
        "north korean hackers bug software",
    )
    for s in snippets:
        low = s.lower().strip()
        if not low or any(n in low for n in noise):
            continue
        about = _mentions_subject(s, symbol, name)
        has_risk = any(h in low for h in CONTROVERSY_HINTS)
        if about and has_risk:
            if any(x in low for x in ("critic", "crítica", "concern", "risk", "problema", "weak")):
                criticisms.append(s)
            else:
                controversies.append(s)
        elif about:
            general.append(s)
        elif has_risk:
            # Ignorar noticias genéricas no atribuibles al token
            continue
        else:
            general.append(s)
    return controversies[:6], criticisms[:6], general[:6]


def extract_team_notes(description: str, snippets: list[str]) -> list[str]:
    notes: list[str] = []
    patterns = [
        r"(?:founded|co-?founded|created|launched)\s+by\s+([^\.\n]{5,80})",
        r"(?:CEO|CTO|founder|co-founder)[:\s]+([^\.\n]{3,60})",
        r"(?:fundado|creado|lanzado)\s+por\s+([^\.\n]{5,80})",
    ]
    corpus = " ".join([description] + snippets)
    for pat in patterns:
        for m in re.finditer(pat, corpus, flags=re.I):
            note = m.group(0).strip()
            if note not in notes:
                notes.append(note[:160])
    if not notes and description:
        # Primeras frases como antecedente de proyecto
        first = re.split(r"(?<=[.!?])\s+", description.strip())
        notes.extend(first[:2])
    return notes[:5]


# ---------------------------------------------------------------------------
# Scoring / decisión
# ---------------------------------------------------------------------------

def score_token(d: TokenDossier) -> ScoreBreakdown:
    s = ScoreBreakdown()

    # Mercado (0-25)
    rank = d.market_cap_rank or 9999
    if rank <= 20:
        s.market = 25
    elif rank <= 50:
        s.market = 22
    elif rank <= 100:
        s.market = 18
    elif rank <= 200:
        s.market = 14
    elif rank <= 500:
        s.market = 10
    else:
        s.market = 5
    if d.change_30d is not None:
        if d.change_30d > 20:
            s.market = clamp(s.market + 2, 0, 25)
        elif d.change_30d < -35:
            s.market = clamp(s.market - 3, 0, 25)

    # Liquidez (0-20)
    vol = d.volume_24h or d.binance_quote_volume or 0
    if vol >= 100_000_000:
        s.liquidity = 20
    elif vol >= 20_000_000:
        s.liquidity = 16
    elif vol >= 5_000_000:
        s.liquidity = 12
    elif vol >= 1_000_000:
        s.liquidity = 8
    else:
        s.liquidity = 4

    # Comunidad (0-15)
    comm = d.community or {}
    telegram = float(comm.get("telegram_channel_user_count") or 0)
    reddit = float(comm.get("reddit_subscribers") or 0)
    community_score = 0.0
    if telegram >= 100_000 or reddit >= 200_000:
        community_score = 15
    elif telegram >= 30_000 or reddit >= 50_000:
        community_score = 11
    elif telegram >= 5_000 or reddit >= 10_000:
        community_score = 7
    elif telegram > 0 or reddit > 0:
        community_score = 4
    else:
        community_score = 2
    s.community = community_score

    # Desarrollo (0-20)
    dev = d.developer or {}
    stars = float(dev.get("stars") or 0)
    forks = float(dev.get("forks") or 0)
    commits = float((dev.get("commit_count_4_weeks") or 0))
    prs = float(dev.get("pull_requests_merged") or 0)
    contrib = float(dev.get("pull_request_contributors") or 0)
    dev_score = 0.0
    if stars >= 5000 or commits >= 50:
        dev_score = 18
    elif stars >= 1000 or commits >= 20:
        dev_score = 14
    elif stars >= 200 or commits >= 5:
        dev_score = 10
    elif stars > 0 or forks > 0 or prs > 0:
        dev_score = 6
    else:
        dev_score = 2
    if contrib >= 20:
        dev_score = clamp(dev_score + 2, 0, 20)
    s.development = dev_score

    # Fundamentos (0-20): descripción, supply, categorías, enlaces
    fund = 0.0
    if len(d.description or "") > 200:
        fund += 6
    elif len(d.description or "") > 50:
        fund += 3
    if d.homepage:
        fund += 3
    if d.repos:
        fund += 4
    if d.whitepaper:
        fund += 3
    if d.categories:
        fund += 2
    circ_ratio = None
    if d.circulating and d.total_supply and d.total_supply > 0:
        circ_ratio = d.circulating / d.total_supply
        if circ_ratio >= 0.7:
            fund += 2
        elif circ_ratio < 0.3:
            fund -= 2
    s.fundamentals = clamp(fund, 0, 20)

    # Penalización por controversia / crítica (solo evidencias atribuibles)
    penalty = 0.0
    penalty += min(12.0, 3.0 * len(d.controversies))
    penalty += min(8.0, 2.0 * len(d.criticisms))
    if d.ath_change_pct is not None and d.ath_change_pct < -90:
        penalty += 3
    # Si faltan datos fundamentales, no castigar como controversia sino score bajo natural
    s.risk_penalty = penalty

    return s


def decide(d: TokenDossier) -> tuple[str, str, list[str]]:
    total = d.score.total
    risks = list(d.risks)
    if d.controversies:
        risks.append("Se detectaron señales de controversia en fuentes abiertas.")
    if (d.volume_24h or 0) < 1_000_000 and (d.binance_quote_volume or 0) < 1_000_000:
        risks.append("Liquidez relativamente baja (mayor slippage / manipulación).")
    if not d.repos and d.score.development <= 4:
        risks.append("Poca evidencia on-chain/GitHub de desarrollo activo.")
    if d.ath_change_pct is not None and d.ath_change_pct < -85:
        risks.append("Precio muy por debajo del ATH (posible value trap).")

    if total >= 75 and len(d.controversies) == 0:
        rec = "ACUMULAR / INVESTIGAR EN PROFUNDIDAD"
        thesis = (
            f"{d.name or d.symbol} muestra combinación favorable de liquidez, "
            f"actividad de desarrollo y presencia comunitaria relativa. "
            f"Apto como candidato a posición especulativa moderada tras DD propio."
        )
    elif total >= 60:
        rec = "VIGILAR / POSICIÓN PEQUEÑA"
        thesis = (
            f"Perfil mixto: hay fundamentos o tracción parcial, pero el score "
            f"({total}/100) no justifica sobreponderar. Útil para watchlist."
        )
    elif total >= 45:
        rec = "EVITAR POR AHORA"
        thesis = (
            f"Señales insuficientes o riesgos elevados frente al upside aparente. "
            f"Solo especulación de alto riesgo con tamaño mínimo."
        )
    else:
        rec = "NO INVERTIR"
        thesis = (
            f"Score débil ({total}/100) y/o controversias relevantes. "
            f"Priorizar preservación de capital."
        )
    return rec, thesis, risks[:8]


# ---------------------------------------------------------------------------
# Enriquecimiento de un token
# ---------------------------------------------------------------------------

async def build_dossier(
    session: aiohttp.ClientSession,
    item: dict,
    cg_cache: dict[str, str],
    coins_by_symbol: dict[str, list[str]] | None = None,
) -> TokenDossier:
    d = TokenDossier(
        symbol=item["symbol"],
        pair=item["pair"],
        binance_quote_volume=item.get("quote_volume"),
        binance_price_change_pct=item.get("change_pct"),
    )
    d.sources.append(f"Binance Spot {d.pair}")

    cg_id = await resolve_coingecko_id(session, d.symbol, cg_cache, coins_by_symbol)
    await asyncio.sleep(2.0)  # rate-limit amable CoinGecko free

    if cg_id:
        d.coingecko_id = cg_id
        try:
            detail = await fetch_coingecko_detail(session, cg_id)
            d.sources.append(f"CoinGecko:{cg_id}")
            d.name = detail.get("name") or d.symbol
            desc = ((detail.get("description") or {}).get("en") or "").strip()
            d.description = strip_html(desc)[:1800]
            d.categories = detail.get("categories") or []
            links = detail.get("links") or {}
            d.homepage = [x for x in (links.get("homepage") or []) if x]
            d.whitepaper = [x for x in (links.get("whitepaper") or []) if x] if isinstance(links.get("whitepaper"), list) else []
            if not d.whitepaper and links.get("whitepaper"):
                d.whitepaper = [str(links.get("whitepaper"))]
            d.repos = [x for x in (links.get("repos_url") or {}).get("github", []) if x]
            d.twitter = links.get("twitter_screen_name") or ""
            d.telegram = (links.get("telegram_channel_identifier") or "")
            d.reddit = links.get("subreddit_url") or ""
            d.genesis_date = detail.get("genesis_date") or ""
            d.market_cap_rank = detail.get("market_cap_rank")
            md = detail.get("market_data") or {}
            d.price_usd = (md.get("current_price") or {}).get("usd")
            d.market_cap = (md.get("market_cap") or {}).get("usd")
            d.fdv = (md.get("fully_diluted_valuation") or {}).get("usd")
            d.volume_24h = (md.get("total_volume") or {}).get("usd")
            d.change_24h = md.get("price_change_percentage_24h")
            d.change_7d = md.get("price_change_percentage_7d")
            d.change_30d = md.get("price_change_percentage_30d")
            d.ath = (md.get("ath") or {}).get("usd")
            d.ath_change_pct = (md.get("ath_change_percentage") or {}).get("usd")
            d.atl = (md.get("atl") or {}).get("usd")
            d.circulating = md.get("circulating_supply")
            d.total_supply = md.get("total_supply")
            d.max_supply = md.get("max_supply")
            d.community = detail.get("community_data") or {}
            d.developer = detail.get("developer_data") or {}
            await asyncio.sleep(2.0)
            d.price_series = await fetch_market_chart(session, cg_id, days=90)
        except Exception as exc:  # noqa: BLE001
            d.antecedents.append(f"CoinGecko parcial/fallo: {exc}")
            # Fallback markets batch-like single id
            try:
                await asyncio.sleep(1.5)
                mk = await fetch_json(
                    session,
                    f"{CG_BASE}/coins/markets",
                    {
                        "vs_currency": "usd",
                        "ids": cg_id,
                        "price_change_percentage": "24h,7d,30d",
                    },
                )
                if isinstance(mk, list) and mk:
                    m0 = mk[0]
                    d.name = d.name or m0.get("name") or d.symbol
                    d.price_usd = m0.get("current_price")
                    d.market_cap = m0.get("market_cap")
                    d.fdv = m0.get("fully_diluted_valuation")
                    d.volume_24h = m0.get("total_volume")
                    d.market_cap_rank = m0.get("market_cap_rank")
                    d.change_24h = m0.get("price_change_percentage_24h_in_currency") or m0.get(
                        "price_change_percentage_24h"
                    )
                    d.change_7d = m0.get("price_change_percentage_7d_in_currency")
                    d.change_30d = m0.get("price_change_percentage_30d_in_currency")
                    d.ath = m0.get("ath")
                    d.ath_change_pct = m0.get("ath_change_percentage")
                    d.circulating = m0.get("circulating_supply")
                    d.total_supply = m0.get("total_supply")
                    d.max_supply = m0.get("max_supply")
                    d.sources.append(f"CoinGeckoMarkets:{cg_id}")
            except Exception as exc2:  # noqa: BLE001
                d.antecedents.append(f"CoinGecko markets fallback fallo: {exc2}")
    else:
        d.name = d.symbol
        d.antecedents.append("No se resolvió ID en CoinGecko; datos limitados a Binance.")

    # Wikipedia + web
    qname = d.name or d.symbol
    wiki_text, wiki_bits = await wiki_summary(session, f"{qname} cryptocurrency")
    if wiki_text:
        d.antecedents.append(wiki_text[:500])
        d.sources.extend([s for s in wiki_bits if s.startswith("http")])
    await asyncio.sleep(0.5)

    queries = [
        f"\"{qname}\" OR \"{d.symbol}\" cryptocurrency controversy OR hack OR lawsuit",
        f"\"{qname}\" founder OR team OR CEO crypto",
        f"\"{d.symbol}\" token unlock OR vesting OR allocation",
    ]
    all_snips: list[str] = []
    for q in queries:
        snips = await ddg_snippets(session, q, limit=6)
        all_snips.extend(snips)
        await asyncio.sleep(1.0)

    cont, crit, gen = classify_snippets(all_snips, symbol=d.symbol, name=d.name or d.symbol)
    d.controversies = cont
    d.criticisms = crit
    d.social_signals = gen[:6]
    d.team_notes = extract_team_notes(d.description, all_snips + wiki_bits)

    # Señales sociales estructuradas
    if d.twitter:
        d.social_signals.insert(0, f"Twitter/X: @{d.twitter}")
    if d.telegram:
        d.social_signals.insert(0, f"Telegram: {d.telegram}")
    tg_users = (d.community or {}).get("telegram_channel_user_count")
    if tg_users:
        d.social_signals.insert(0, f"Telegram users (CG): {tg_users}")

    d.score = score_token(d)
    d.recommendation, d.thesis, d.risks = decide(d)
    return d


# ---------------------------------------------------------------------------
# Gráficos
# ---------------------------------------------------------------------------

def plot_price(d: TokenDossier, out_dir: Path) -> str:
    if not plt or len(d.price_series) < 5:
        return ""
    fig, ax = plt.subplots(figsize=(8, 3.2))
    ax.plot(d.price_series, color="#1f6feb", linewidth=1.5)
    ax.set_title(f"{d.symbol} — precio USD ~90d (CoinGecko)")
    ax.set_xlabel("Observaciones")
    ax.set_ylabel("USD")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    path = out_dir / f"chart_{d.symbol}.png"
    fig.savefig(path, dpi=120)
    plt.close(fig)
    return str(path.name)


def plot_scoreboard(dossiers: list[TokenDossier], out_dir: Path) -> str:
    if not plt or not dossiers:
        return ""
    labels = [d.symbol for d in dossiers]
    totals = [d.score.total for d in dossiers]
    colors = [
        "#2da44e" if t >= 75 else "#d4a72c" if t >= 60 else "#cf222e" if t < 45 else "#9a6700"
        for t in totals
    ]
    fig, ax = plt.subplots(figsize=(10, 4.5))
    ax.bar(labels, totals, color=colors)
    ax.set_ylim(0, 100)
    ax.set_ylabel("Score / 100")
    ax.set_title("Hoja de evaluación comparativa — Score de inversión")
    ax.axhline(75, color="#2da44e", ls="--", lw=0.8, alpha=0.7)
    ax.axhline(60, color="#d4a72c", ls="--", lw=0.8, alpha=0.7)
    ax.axhline(45, color="#cf222e", ls="--", lw=0.8, alpha=0.7)
    for i, v in enumerate(totals):
        ax.text(i, v + 1.5, f"{v:.0f}", ha="center", fontsize=8)
    fig.tight_layout()
    path = out_dir / "scoreboard.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path.name


def plot_radar(dossiers: list[TokenDossier], out_dir: Path) -> str:
    """Radar promedio de dimensiones (sobre los 10)."""
    if not plt or not dossiers:
        return ""
    dims = ["market", "liquidity", "community", "development", "fundamentals"]
    maxes = {"market": 25, "liquidity": 20, "community": 15, "development": 20, "fundamentals": 20}
    avg = []
    for dim in dims:
        vals = [getattr(d.score, dim) / maxes[dim] * 100 for d in dossiers]
        avg.append(sum(vals) / len(vals))
    labels = ["Mercado", "Liquidez", "Comunidad", "Dev", "Fundamentos"]
    angles = [n / float(len(labels)) * 2 * 3.14159265 for n in range(len(labels))]
    angles += angles[:1]
    avg += avg[:1]
    fig, ax = plt.subplots(figsize=(5.5, 5.5), subplot_kw=dict(polar=True))
    ax.plot(angles, avg, color="#1f6feb", linewidth=2)
    ax.fill(angles, avg, color="#1f6feb", alpha=0.25)
    ax.set_xticks(angles[:-1])
    ax.set_xticklabels(labels)
    ax.set_yticklabels([])
    ax.set_title("Perfil promedio del sample (normalizado)")
    fig.tight_layout()
    path = out_dir / "radar_avg.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path.name


# ---------------------------------------------------------------------------
# Informe Markdown
# ---------------------------------------------------------------------------

def md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def render_report(dossiers: list[TokenDossier], out_dir: Path, meta: dict) -> Path:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    scoreboard = plot_scoreboard(dossiers, out_dir)
    radar = plot_radar(dossiers, out_dir)
    for d in dossiers:
        d.chart_path = plot_price(d, out_dir)

    lines: list[str] = []
    lines.append(f"# Monografía de investigación: {len(dossiers)} tokens SPOT al azar")
    lines.append("")
    lines.append(f"**Generado:** {now}  ")
    lines.append(f"**Semilla:** `{meta.get('seed')}`  ")
    lines.append(
        "**Fuentes agregadas:** Binance Spot API, CoinGecko (mercado/comunidad/dev), "
        "Wikipedia, búsqueda abierta DuckDuckGo (snippets)."
    )
    lines.append("")
    lines.append(
        "> **Aviso:** Esto es investigación asistida por datos públicos y heurísticas. "
        "**No es asesoría financiera.** Verifica siempre fuentes primarias, tokenomics "
        "on-chain y riesgos legales antes de invertir."
    )
    lines.append("")
    lines.append("## 1. Resumen ejecutivo")
    lines.append("")
    lines.append(
        "Se seleccionó una muestra aleatoria de tokens con mercado Spot en Binance, "
        "se promediaron señales cuantitativas (precio, volumen, capitalización, actividad "
        "de desarrollo y comunidad) y cualitativas (descripción, equipo/antecedentes, "
        "controversias y críticas en fuentes abiertas). Cada activo recibe un score 0–100 "
        "y una recomendación operativa de investigación."
    )
    lines.append("")
    if scoreboard:
        lines.append(f"![Scoreboard]({scoreboard})")
        lines.append("")
    if radar:
        lines.append(f"![Radar promedio]({radar})")
        lines.append("")

    # Tabla comparativa
    lines.append("## 2. Tabla comparativa (hoja de evaluación)")
    lines.append("")
    lines.append(
        "| # | Token | Nombre | Rank | Precio | Cap | Vol 24h | Δ30d | Score | Decisión |"
    )
    lines.append("|---|-------|--------|------|--------|-----|---------|------|-------|----------|")
    ordered = sorted(dossiers, key=lambda x: x.score.total, reverse=True)
    for i, d in enumerate(ordered, 1):
        lines.append(
            "| {i} | **{sym}** | {name} | {rank} | {px} | {cap} | {vol} | {d30} | **{sc}** | {rec} |".format(
                i=i,
                sym=d.symbol,
                name=md_escape((d.name or "")[:22]),
                rank=d.market_cap_rank or "N/D",
                px=fmt_usd(d.price_usd),
                cap=fmt_usd(d.market_cap),
                vol=fmt_usd(d.volume_24h or d.binance_quote_volume),
                d30=fmt_pct(d.change_30d),
                sc=d.score.total,
                rec=d.recommendation.split("/")[0].strip(),
            )
        )
    lines.append("")

    lines.append("### Desglose de score (promedio de dimensiones)")
    lines.append("")
    lines.append("| Token | Mercado/25 | Liquidez/20 | Comunidad/15 | Dev/20 | Fund/20 | Penalización | Total |")
    lines.append("|-------|------------|-------------|--------------|--------|---------|--------------|-------|")
    for d in ordered:
        s = d.score
        lines.append(
            f"| {d.symbol} | {s.market:.0f} | {s.liquidity:.0f} | {s.community:.0f} | "
            f"{s.development:.0f} | {s.fundamentals:.0f} | -{s.risk_penalty:.0f} | **{s.total:.1f}** |"
        )
    lines.append("")

    # Metodología
    lines.append("## 3. Metodología")
    lines.append("")
    lines.append("1. **Universo:** pares Spot `TRADING` en Binance (preferencia USDT).")
    lines.append("2. **Muestreo:** selección aleatoria estratificada por liquidez mínima.")
    lines.append("3. **Mercado/comunidad/dev:** CoinGecko `/coins/{id}` + chart 90d.")
    lines.append("4. **Antecedentes:** extracto Wikipedia + descripción CoinGecko.")
    lines.append("5. **Controversia/crítica/equipo:** snippets de búsqueda abierta + heurísticas NLP ligeras.")
    lines.append("6. **Score:** suma ponderada menos penalización por riesgo reputacional.")
    lines.append("")
    lines.append(
        "El “promedio de información en internet y redes” se construye combinando "
        "métricas cuantitativas de comunidad (Telegram/Reddit vía CoinGecko) con "
        "señales textuales públicas; no sustituye un sentiment engine propietario."
    )
    lines.append("")

    # Capítulos por token
    lines.append("## 4. Dossiers monográficos por token")
    lines.append("")
    for idx, d in enumerate(ordered, 1):
        lines.append(f"### 4.{idx} {d.name or d.symbol} (`{d.symbol}` / `{d.pair}`)")
        lines.append("")
        if d.chart_path:
            lines.append(f"![{d.symbol} chart]({d.chart_path})")
            lines.append("")
        lines.append("#### Ficha de mercado")
        lines.append("")
        lines.append("| Campo | Valor |")
        lines.append("|-------|-------|")
        rows = [
            ("CoinGecko ID", d.coingecko_id or "N/D"),
            ("Rank mcap", d.market_cap_rank or "N/D"),
            ("Precio USD", fmt_usd(d.price_usd)),
            ("Market cap", fmt_usd(d.market_cap)),
            ("FDV", fmt_usd(d.fdv)),
            ("Volumen 24h", fmt_usd(d.volume_24h)),
            ("Volumen Binance (quote)", fmt_usd(d.binance_quote_volume)),
            ("Δ24h", fmt_pct(d.change_24h if d.change_24h is not None else d.binance_price_change_pct)),
            ("Δ7d", fmt_pct(d.change_7d)),
            ("Δ30d", fmt_pct(d.change_30d)),
            ("ATH", f"{fmt_usd(d.ath)} ({fmt_pct(d.ath_change_pct)})"),
            ("Circulating", f"{d.circulating:,.0f}" if d.circulating else "N/D"),
            ("Total supply", f"{d.total_supply:,.0f}" if d.total_supply else "N/D"),
            ("Max supply", f"{d.max_supply:,.0f}" if d.max_supply else "N/D"),
            ("Categorías", ", ".join(d.categories[:6]) if d.categories else "N/D"),
            ("Génesis", d.genesis_date or "N/D"),
        ]
        for k, v in rows:
            lines.append(f"| {k} | {md_escape(str(v))} |")
        lines.append("")

        lines.append("#### Descripción del proyecto")
        lines.append("")
        lines.append(d.description[:1200] if d.description else "_Sin descripción disponible._")
        lines.append("")

        lines.append("#### Equipo de desarrollo y antecedentes")
        lines.append("")
        if d.team_notes:
            for n in d.team_notes:
                lines.append(f"- {n}")
        else:
            lines.append("- No se extrajo equipo nominativo confiable en fuentes abiertas.")
        if d.antecedents:
            lines.append("")
            lines.append("**Antecedentes relevantes:**")
            for a in d.antecedents[:4]:
                lines.append(f"- {a}")
        if d.repos or d.homepage or d.whitepaper:
            lines.append("")
            lines.append("**Enlaces:**")
            for u in (d.homepage[:2] + d.whitepaper[:1] + d.repos[:3]):
                lines.append(f"- {u}")
        lines.append("")

        lines.append("#### Comunidad y redes")
        lines.append("")
        comm = d.community or {}
        lines.append("| Métrica | Valor |")
        lines.append("|---------|-------|")
        lines.append(f"| Twitter/X | @{d.twitter or 'N/D'} |")
        lines.append(f"| Telegram id | {d.telegram or 'N/D'} |")
        lines.append(f"| Telegram users | {comm.get('telegram_channel_user_count', 'N/D')} |")
        lines.append(f"| Reddit subscribers | {comm.get('reddit_subscribers', 'N/D')} |")
        lines.append(f"| Reddit URL | {d.reddit or 'N/D'} |")
        lines.append("")
        if d.social_signals:
            lines.append("**Señales / snippets sociales:**")
            for s in d.social_signals[:5]:
                lines.append(f"- {s}")
            lines.append("")

        lines.append("#### Actividad de desarrollo (GitHub vía CoinGecko)")
        lines.append("")
        dev = d.developer or {}
        lines.append("| Métrica | Valor |")
        lines.append("|---------|-------|")
        for k in (
            "stars",
            "forks",
            "subscribers",
            "total_issues",
            "closed_issues",
            "pull_requests_merged",
            "pull_request_contributors",
            "commit_count_4_weeks",
        ):
            lines.append(f"| {k} | {dev.get(k, 'N/D')} |")
        lines.append("")

        lines.append("#### Controversias")
        lines.append("")
        if d.controversies:
            for c in d.controversies:
                lines.append(f"- {c}")
        else:
            lines.append("- No se detectaron snippets fuertes de controversia en la muestra de búsqueda.")
        lines.append("")

        lines.append("#### Críticas")
        lines.append("")
        if d.criticisms:
            for c in d.criticisms:
                lines.append(f"- {c}")
        else:
            lines.append("- Sin críticas textuales destacadas en snippets (no implica ausencia real).")
        lines.append("")

        lines.append("#### Hoja de decisión de inversión")
        lines.append("")
        lines.append(f"- **Score total:** **{d.score.total}/100**")
        lines.append(f"- **Recomendación:** **{d.recommendation}**")
        lines.append(f"- **Tesis:** {d.thesis}")
        lines.append("- **Riesgos clave:**")
        if d.risks:
            for r in d.risks:
                lines.append(f"  - {r}")
        else:
            lines.append("  - Riesgos estándar de criptoactivos (volatilidad, regulación, smart-contract).")
        lines.append("")
        lines.append("---")
        lines.append("")

    # Conclusión
    lines.append("## 5. Síntesis final para el comité de inversión")
    lines.append("")
    buys = [d for d in ordered if d.score.total >= 75]
    watch = [d for d in ordered if 60 <= d.score.total < 75]
    avoid = [d for d in ordered if d.score.total < 60]
    lines.append(
        f"- **Candidatos a profundizar (score ≥75):** "
        f"{', '.join(d.symbol for d in buys) or 'ninguno'}."
    )
    lines.append(
        f"- **Watchlist (60–74):** "
        f"{', '.join(d.symbol for d in watch) or 'ninguno'}."
    )
    lines.append(
        f"- **Evitar / no priorizar (<60):** "
        f"{', '.join(d.symbol for d in avoid) or 'ninguno'}."
    )
    lines.append("")
    lines.append(
        "Priorizar due diligence manual sobre: token unlocks reales, vesting del equipo, "
        "auditorías, ingresos del protocolo, y jurisdicción. La API de Binance **no** "
        "expone calendarios de liberación ni asignaciones; conviene cruzar con "
        "TokenUnlocks / documentación oficial del proyecto."
    )
    lines.append("")
    lines.append("## 6. Apéndice — fuentes por token")
    lines.append("")
    for d in ordered:
        lines.append(f"- **{d.symbol}:** " + "; ".join(d.sources[:6]))
    lines.append("")

    report_path = out_dir / "monografia_tokens.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    # JSON machine-readable
    payload = {
        "generated_at": now,
        "meta": meta,
        "tokens": [],
    }
    for d in ordered:
        item = asdict(d)
        item["score_total"] = d.score.total
        payload["tokens"].append(item)
    (out_dir / "monografia_tokens.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

async def run(count: int, seed: int | None, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        print("[1/4] Listando universo Spot Binance...")
        universe = await list_binance_spot_bases(session)
        print(f"      Universo usable: {len(universe)} bases")
        picked = sample_tokens(universe, count, seed)
        print("[2/4] Muestra aleatoria:")
        for p in picked:
            print(f"      - {p['symbol']:8} {p['pair']:12} vol≈{p['quote_volume']:.0f}")

        print("[3/4] Recolectando monografías (CoinGecko + web)...")
        print("      Indexando CoinGecko /coins/list...")
        coins_by_symbol = await load_coingecko_symbol_index(session)
        print(f"      Símbolos indexados: {len(coins_by_symbol)}")
        await asyncio.sleep(2.0)
        cg_cache: dict[str, str] = {}
        dossiers: list[TokenDossier] = []
        for i, item in enumerate(picked, 1):
            print(f"      ({i}/{len(picked)}) {item['symbol']}...")
            try:
                d = await build_dossier(session, item, cg_cache, coins_by_symbol)
            except Exception as exc:  # noqa: BLE001
                d = TokenDossier(symbol=item["symbol"], pair=item["pair"], name=item["symbol"])
                d.antecedents.append(f"Error de recolección: {exc}")
                d.score = score_token(d)
                d.recommendation, d.thesis, d.risks = decide(d)
            dossiers.append(d)
            await asyncio.sleep(2.0)

        print("[4/4] Redactando informe + gráficos...")
        meta = {
            "seed": seed,
            "count": count,
            "universe_size": len(universe),
            "picked": [p["symbol"] for p in picked],
            "run_id": hashlib.sha1(f"{time.time()}-{seed}".encode()).hexdigest()[:10],
        }
        report = render_report(dossiers, out, meta)
        print(f"\nOK -> {report}")
        print(f"JSON -> {out / 'monografia_tokens.json'}")
        return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Monografía de tokens SPOT al azar")
    parser.add_argument("--count", type=int, default=10, help="Cantidad de tokens (default 10)")
    parser.add_argument("--seed", type=int, default=None, help="Semilla RNG reproducible")
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Directorio de salida (default reports/monograph_TIMESTAMP)",
    )
    args = parser.parse_args()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(args.out) if args.out else Path("reports") / f"monograph_{ts}"
    try:
        asyncio.run(run(args.count, args.seed, out))
    except KeyboardInterrupt:
        print("Cancelado.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
