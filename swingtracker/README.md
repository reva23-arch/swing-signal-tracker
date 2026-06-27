# Live Swing Signal Tracker

Scans ChartLink's screener in real time, gets a Gemini signal for each match,
logs paper positions, and tracks running P&L against live prices.

**No real orders are placed anywhere — this is purely a tracking/estimation tool.**

## How it works

1. **ChartLink scan** — hits ChartLink's screener (the same one chartink.com/screener/
   uses) with a scan clause you define. Returns stocks matching your conditions
   right now, with live price, % change, and volume.
2. **Gemini signal** — each matching stock's snapshot is sent to Gemini
   (`gemini-2.5-flash`), which returns BUY / SELL / HOLD with a confidence
   score and rationale, as structured JSON.
3. **Paper positions** — every fresh BUY signal (for a symbol you don't already
   have an open position in) is logged with the current price, a 3% stop-loss,
   and a 6% target.
4. **Live tracking** — every time you refresh, open positions are checked against
   live prices (via Yahoo Finance) to see if the stop-loss or target was hit, and
   running P&L is shown.

## Setup

### 1. Install dependencies
```bash
cd backend
pip install -r requirements.txt
```

### 2. Get a free Gemini API key
Go to **aistudio.google.com**, sign in with a Google account, and click
"Get API key" — no credit card required. Gemini's free tier gives you a
generous daily quota, more than enough for this tool.

### 3. Set your API key
```bash
# Windows (Command Prompt)
set GEMINI_API_KEY=your-key-here

# Mac/Linux
export GEMINI_API_KEY=your-key-here
```

### 4. Run the server
```bash
uvicorn main:app --reload --port 8000
```

### 5. Open the dashboard
Visit http://localhost:8000

## Using your own ChartLink scan

The textarea at the top of the dashboard is pre-filled with a default scan
(price above its 20-day average with rising RSI and a volume surge). To use
your own:

1. Go to chartink.com/screener/ and build a scan with your own conditions
2. Click "Run Scan" there — open your browser's dev tools (F12) → Network tab
3. Find the request to `screener/process` and look at its form data — copy
   the `scan_clause` value
4. Paste that value into the textarea on the dashboard and click "Run scan now"

## Adjusting stop-loss / target / Gemini's rules

Edit `backend/main.py`:
- `STOP_LOSS_PCT` and `TARGET_PCT` near the top control the paper SL/target
- `SYSTEM_PROMPT` controls how Gemini evaluates each scan match
- `GEMINI_MODEL` is set to `gemini-2.5-flash` — fast and within the free tier

## Notes

- ChartLink scraping is unofficial (no public API) — if ChartLink changes their
  site structure, the scan may need updating.
- Live price tracking uses Yahoo Finance (`SYMBOL.NS`) — works for NSE-listed stocks.
- The database (`positions.db`) is a local SQLite file created automatically in
  the `backend/` folder — delete it to reset your paper trading history.
