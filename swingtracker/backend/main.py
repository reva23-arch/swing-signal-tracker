"""
Live Swing Signal Tracker
- Scans ChartLink (real-time) for stocks matching your screener conditions
- Sends each match to Gemini for a BUY / SELL / HOLD signal
- Logs signals as paper positions (no real orders) and tracks running P&L
  against live prices, with a fixed stop-loss / target
"""

import os
import json
import sqlite3
import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from datetime import datetime
from typing import Optional
from google import genai
import asyncio
from google.genai import types

app = FastAPI(title="Live Swing Signal Tracker")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
gemini_client = genai.Client(api_key=GEMINI_API_KEY)
GEMINI_MODEL = "gemini-2.5-flash"

DB_PATH = os.path.join(os.path.dirname(__file__), "positions.db")


# Default ChartLink screener: price > 2% above 20-day SMA, RSI between 45-70,
# volume > 1.2x the 20-day average volume. Edit this in the UI to use your
# own scan — copy the "scan_clause" from chartink.com/screener/ after
# building your scan there.
DEFAULT_SCAN_CLAUSE = (
    "( {cash} ( latest close > 1.02 * latest sma( latest close , 20 ) "
    "and latest rsi(14) > 45 and latest rsi(14) < 70 "
    "and latest volume > 1.2 * latest sma( latest volume , 20 ) ) )"
)

STOP_LOSS_PCT = 0.03   # paper stop-loss: 3% below entry
TARGET_PCT    = 0.06   # paper target: 6% above entry


# ── DB setup ──────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            scanned_at TEXT,
            action TEXT,
            confidence REAL,
            rationale TEXT,
            entry_price REAL,
            status TEXT DEFAULT 'open',     -- open | target_hit | stop_hit | closed
            exit_price REAL,
            exit_at TEXT,
            stop_loss REAL,
            target REAL
        )
    """)
    conn.commit()
    conn.close()

init_db()


# ── Models ────────────────────────────────────────────────────────────────

class ScanRequest(BaseModel):
    scan_clause: Optional[str] = None


# ── ChartLink live scan ──────────────────────────────────────────────────

async def chartink_scan(scan_clause: str) -> list[dict]:
    """
    Hits ChartLink's screener endpoint (the same one chartink.com/screener/
    uses in the browser) and returns the list of stocks currently matching
    the given scan_clause. This is live/real-time data, refreshed every
    time you call it.
    """
    browser_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        page = await client.get("https://chartink.com/screener/", headers=browser_headers)

        soup = BeautifulSoup(page.text, "html.parser")
        token_tag = soup.find("meta", {"name": "csrf-token"})
        if not token_tag:
            snippet = page.text[:500].replace("\n", " ")
            raise HTTPException(
                502,
                f"Could not load ChartLink screener page (no CSRF token found). "
                f"Status: {page.status_code}. Response started with: {snippet}"
            )
        csrf_token = token_tag["content"]

        resp = await client.post(
            "https://chartink.com/screener/process",
            data={"scan_clause": scan_clause},
            headers={
                **browser_headers,
                "x-csrf-token": csrf_token,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://chartink.com/screener/",
                "Origin": "https://chartink.com",
            },
            cookies=page.cookies,
        )

    if resp.status_code != 200:
        raise HTTPException(502, f"ChartLink returned {resp.status_code}: {resp.text[:300]}")

    payload = resp.json()
    if "data" not in payload:
        raise HTTPException(502, f"Unexpected ChartLink response: {json.dumps(payload)[:300]}")

    return payload["data"]


# ── Live price (for P&L tracking of open positions) ─────────────────────

async def get_live_price(nse_symbol: str) -> Optional[float]:
    """Fetch the latest traded price for an NSE symbol via Yahoo Finance."""
    yahoo_symbol = f"{nse_symbol}.NS"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}?range=1d&interval=1m"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        data = r.json()
        result = data["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
        closes = [c for c in closes if c is not None]
        if closes:
            return float(closes[-1])
        return float(result["meta"]["regularMarketPrice"])
    except Exception:
        return None


# ── Gemini signal engine ─────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a swing trading assistant reviewing stocks that have
already passed a technical screener (the screener already filtered for momentum,
RSI range, and volume surge conditions — so every stock you see has cleared those
basic criteria).

Given a snapshot of one stock's current data, decide whether NOW is a good moment
to take a swing position, or whether to wait/avoid.

Favor BUY when: the price change today is positive but not extreme (a strong move
already exhausted is riskier to chase), and volume confirms genuine interest.
Favor HOLD/SELL when: the move looks overextended for one day, or data looks thin/unreliable."""

SIGNAL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action":     {"type": "STRING", "enum": ["BUY", "SELL", "HOLD"]},
        "confidence": {"type": "NUMBER"},
        "rationale":  {"type": "STRING"},
    },
    "required": ["action", "confidence", "rationale"],
}


def get_ai_signal(snapshot: dict) -> dict:
    """Get a BUY/SELL/HOLD signal from Gemini for one stock snapshot."""
    if not GEMINI_API_KEY:
        raise HTTPException(400, "GEMINI_API_KEY not set in environment")

    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=json.dumps(snapshot),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=SIGNAL_SCHEMA,
            max_output_tokens=512,
            thinking_config = types.ThinkingConfig(thinking_budget = 0),
        ),
    )

    if not response.text:
        raise ValueError(f"Empty response from Gemini (finish_reason: {response.candidates[0].finish_reason if response.candidates else 'unknown'})")

    return json.loads(response.text)


# ── Endpoints ────────────────────────────────────────────────────────────

@app.post("/scan")
async def run_scan(req: ScanRequest):
    scan_clause = req.scan_clause or DEFAULT_SCAN_CLAUSE

    rows = await chartink_scan(scan_clause)
    now = datetime.utcnow().isoformat()

    conn = get_db()
    existing_open = {r["symbol"] for r in conn.execute(
        "SELECT symbol FROM signals WHERE status='open'"
    ).fetchall()}

    results = []
    for i, row in enumerate(rows):
        symbol = row.get("nsecode") or row.get("bsecode") or row.get("name")
        if not symbol:
            continue

        snapshot = {
            "symbol": symbol,
            "name": row.get("name"),
            "close": row.get("close"),
            "percent_change": row.get("per_chg"),
            "volume": row.get("volume"),
        }
        if i >0:
            await asyncio.sleep(4)
        try:
            signal = get_ai_signal(snapshot)
        except Exception as e:
            signal = {"action": "HOLD", "confidence": 0, "rationale": f"Signal error: {e}"}

        entry = {
            "symbol": symbol,
            "scanned_at": now,
            "action": signal["action"],
            "confidence": signal["confidence"],
            "rationale": signal["rationale"],
            "price": row.get("close"),
            "logged": False,
        }

        # Log as a paper position only on a fresh BUY for a symbol we don't
        # already have open
        if signal["action"] == "BUY" and symbol not in existing_open:
            price = float(row.get("close") or 0)
            conn.execute(
                """INSERT INTO signals
                   (symbol, scanned_at, action, confidence, rationale,
                    entry_price, status, stop_loss, target)
                   VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
                (symbol, now, signal["action"], signal["confidence"], signal["rationale"],
                 price, price * (1 - STOP_LOSS_PCT), price * (1 + TARGET_PCT))
            )
            existing_open.add(symbol)
            entry["logged"] = True

        results.append(entry)

    conn.commit()
    conn.close()

    return {"scan_clause": scan_clause, "matches": len(rows), "signals": results}


@app.get("/positions")
async def get_positions():
    conn = get_db()

    # Refresh open positions with live prices and check SL/target
    open_rows = conn.execute("SELECT * FROM signals WHERE status='open'").fetchall()
    for row in open_rows:
        price = await get_live_price(row["symbol"])
        if price is None:
            continue
        if price <= row["stop_loss"]:
            conn.execute(
                "UPDATE signals SET status='stop_hit', exit_price=?, exit_at=? WHERE id=?",
                (price, datetime.utcnow().isoformat(), row["id"])
            )
        elif price >= row["target"]:
            conn.execute(
                "UPDATE signals SET status='target_hit', exit_price=?, exit_at=? WHERE id=?",
                (price, datetime.utcnow().isoformat(), row["id"])
            )
    conn.commit()

    open_positions = []
    for row in conn.execute("SELECT * FROM signals WHERE status='open'").fetchall():
        live = await get_live_price(row["symbol"])
        pnl_pct = ((live - row["entry_price"]) / row["entry_price"] * 100) if live else None
        open_positions.append({**dict(row), "live_price": live, "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None})

    closed_positions = []
    for row in conn.execute("SELECT * FROM signals WHERE status != 'open' ORDER BY exit_at DESC").fetchall():
        pnl_pct = ((row["exit_price"] - row["entry_price"]) / row["entry_price"] * 100) if row["exit_price"] else None
        closed_positions.append({**dict(row), "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None})

    total_closed = len(closed_positions)
    wins = sum(1 for p in closed_positions if (p["pnl_pct"] or 0) > 0)
    win_rate = round(wins / total_closed * 100, 1) if total_closed else 0
    avg_pnl = round(sum(p["pnl_pct"] or 0 for p in closed_positions) / total_closed, 2) if total_closed else 0

    conn.close()

    return {
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "summary": {
            "open_count": len(open_positions),
            "closed_count": total_closed,
            "win_rate_pct": win_rate,
            "avg_realized_pnl_pct": avg_pnl,
        }
    }


@app.post("/positions/{position_id}/close")
async def close_position(position_id: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM signals WHERE id=?", (position_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Position not found")
    if row["status"] != "open":
        conn.close()
        raise HTTPException(400, "Position already closed")

    price = await get_live_price(row["symbol"])
    if price is None:
        conn.close()
        raise HTTPException(502, "Could not fetch live price")

    conn.execute(
        "UPDATE signals SET status='closed', exit_price=?, exit_at=? WHERE id=?",
        (price, datetime.utcnow().isoformat(), position_id)
    )
    conn.commit()
    conn.close()
    return {"id": position_id, "exit_price": price, "status": "closed"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/default-scan")
def default_scan():
    return {"scan_clause": DEFAULT_SCAN_CLAUSE}


# ── Trade setup checker (R:R calculator + GO/REVIEW signal) ──────────────

class TradeCheckRequest(BaseModel):
    symbol: str
    entry: float
    stop_loss: float
    target1: float
    target2: float


@app.post("/trade-check")
def trade_check(req: TradeCheckRequest):
    risk_per_share = req.entry - req.stop_loss
    if risk_per_share <= 0:
        raise HTTPException(400, "Stop loss must be below entry price")

    rr_t1 = (req.target1 - req.entry) / risk_per_share
    rr_t2 = (req.target2 - req.entry) / risk_per_share
    sl_pct = (risk_per_share / req.entry) * 100

    checks = {
        "rr_t1_ok": rr_t1 >= 2,
        "rr_t2_ok": rr_t2 >= 3,
        "sl_pct_ok": sl_pct <= 8,
    }
    signal = "GO" if all(checks.values()) else "REVIEW"

    weak_points = []
    if not checks["rr_t1_ok"]:
        weak_points.append(f"R:R(T1) = {rr_t1:.2f}x is below the 2x minimum")
    if not checks["rr_t2_ok"]:
        weak_points.append(f"R:R(T2) = {rr_t2:.2f}x is below the 3x minimum")
    if not checks["sl_pct_ok"]:
        weak_points.append(f"SL% = {sl_pct:.2f}% is above the 8% maximum")

    return {
        "symbol": req.symbol,
        "risk_per_share": round(risk_per_share, 2),
        "rr_t1": round(rr_t1, 2),
        "rr_t2": round(rr_t2, 2),
        "sl_pct": round(sl_pct, 2),
        "signal": signal,
        "weak_points": weak_points,
    }

# Serve frontend
app.mount("/", StaticFiles(directory="../frontend", html=True), name="frontend")
