# 🕷️ WebSwinger — Automated NSE Equity Swing & Multibagger Desk

A **100% automated, zero-budget (`₹0` data stack), cash-segment-only NSE equity research and alerting desk** with **zero automated order execution**. WebSwinger scans liquid Indian equities daily and weekly, grades breakouts and company filings with Gemini, guards entries with a 2-stage Anti-Snake live watcher, and delivers plain-English-first Telegram cards so you stay completely in control of every trade.

---

## Overview & Design Philosophy

- **₹0 Data Stack:** Built strictly on free public sources (`nse`, `yfinance`, NSE XBRL/SHP/Reg-30 PDFs, Screener.in public shareholding fallback, PIB RSS) cached locally in SQLite.
- **Cash-Segment Only:** Strictly NSE `EQ` series — zero F&O, intraday leverage, forex, or crypto.
- **Human-in-the-Loop Safety:** No broker API keys or auto-orders. Every alert tells you *what to check*, *what price not to chase*, and *where to place your GTT Stop-Loss & Target* manually.
- **Plain-English First + Compact Proof:** Every Telegram message opens with a 1–2 line plain-English summary and verdict, followed by compact quantitative proof below.
- **Two Decoupled Engines:** Daily short-term swing setups (`web_swing/`) never interfere with long-horizon multibagger discovery (`long_web/`).

---

## System Architecture

```text
                        ┌───────────────────────────────────────┐
                        │   Free Public Data Sources (₹0)       │
                        │  NSE Bhavcopy/API • XBRL • PDFs       │
                        │  yfinance • Screener SHP • PIB RSS    │
                        └───────────────┬───────────────────────┘
                                        │
                 ┌──────────────────────┴──────────────────────┐
                 ▼                                             ▼
   ┌───────────────────────────┐                 ┌───────────────────────────┐
   │  🕷️ WebSwinger Daily       │                 │  🕸️ Long-Web Engine        │
   │  web_digest.py +          │                 │  long_web/                │
   │  web_swing/               │                 │                           │
   ├───────────────────────────┤                 ├───────────────────────────┤
   │ • Incremental OHLCV DB    │                 │ • Read-only OHLCV reader  │
   │ • 8 Native Setups + Gate1 │                 │ • 10 Forensic Kill-Switch │
   │ • 3Y Simulator (Snake)    │                 │ • 4-Track (A/B/C/D) + Val │
   │ • Dual-Chart + AI Auditor │                 │ • Smart-Money & HFT Net   │
   │ • 2-Stage Live Watcher    │                 │ • Sector MRS & Breadth    │
   │ • Mood Gate & Bot Cmds    │                 │ • PDF Concall/PPT Dossier │
   └─────────────┬─────────────┘                 └─────────────┬─────────────┘
                 │                                             │
                 └──────────────────────┬──────────────────────┘
                                        ▼
                 ┌─────────────────────────────────────────────┐
                 │  Telegram Bot (Plain Summary + Proof)       │
                 │  Morning • Live Alerts • 20:00 Digest • Sun │
                 │  Manual GTT execution in your broker        │
                 └─────────────────────────────────────────────┘
```

---

## Key Capabilities

### 1. Native Zero-Touch EOD Scanner (`web_digest.py` + `web_swing/native_scanner.py`)
- Maintains an incremental local SQLite daily OHLCV cache (`data/ohlcv_cache.db`, ~734 liquid NSE stocks).
- Enforces **Gate-1 hard liquidity & surveillance filters** (EQ series, non-ETF, `>= ₹10 Cr` turnover, price band `> 5%`, clean surveillance status).
- Evaluates the **Minervini 8-Point Trend Template** alongside **8 institutional swing setups**:
  - `RADAR-RS` (52W-high relative-strength leaders)
  - `SW-VCP` (Minervini volatility contraction coils)
  - `SW-DARVAS` (tight Darvas box breakouts)
  - `SW-NOSUPPLY` (narrow-spread low-volume MA pullbacks)
  - `SW-POCKET` (institutional pocket pivots off 10 SMA)
  - `SW-MAUR` (2-day MA shakeout & reclaim)
  - `SW-BREAKOUT` (confirmed 60D resistance breakouts)
  - `SW-EP` (episodic pivot earnings/news gaps)
- Applies `RSNHBP` and `TIGHT3` quality boosters, generates Daily + Weekly candlestick charts, and audits top candidates with Gemini (`config/ai_config.json` model fallback chain).

### 2. 3-Year Historical Stock Simulator — "Snake Score" (`web_swing/stock_simulator.py`)
- Replays ~3 years of stock-specific Stage-2 breakouts with realistic **0.70% Indian friction/slippage** (brokerage, STT, stamp duty, impact).
- Splits performance into **Bull vs. Bear Nifty regime** (`WR`, `Avg R`, `Profit Factor`, `Median MAE in ATR`).
- Classifies each stock's breakout DNA as **`CLEAN RUNNER`**, **`SELECTIVE`**, or **`HIGH-SNAKE`** (frequent fakeout traps).

### 3. 2-Stage Anti-Snake Live Watcher & Market Mood Gate (`web_swing/live_watcher.py`)
- Skips the noisy opening 15 minutes (`09:15–09:30 IST`), then polls every 5 minutes (`09:30–15:25 IST`).
- **2-Stage Confirmation (with anti-spam deduplication):**
  1. `👀 EARLY WATCH` — fires once per symbol per day when LTP crosses the trigger; holds 1–2 cycles (5–10 mins) to filter opening spikes.
  2. `🟢 FINAL CALL — GOOD TO BUY` — fires with chart photo only after holding above trigger with VWAP, upper-35% intraday range, time-adjusted `RVOL >= 1.3x`, and sector/heat caps passing.
  3. `🐍 FAKEOUT CANCELLED` — fires once if an armed stock slips back below trigger.
- **Live Market Mood Gate:** Monitors Nifty 50, India VIX, and NSE advance/decline breadth (`BULLISH` / `CAUTIOUS` / `RISK_OFF`). Automatically mutes new BUY alerts on `RISK_OFF` days while continuing to monitor open Stop-Losses and Targets.
- **Sector Headwind Gate:** Blocks solo breakouts if the stock's sector index falls `<= -0.80%` intraday.
- **Hybrid Exits:** Intraday `HARD_SL` and `TARGET_1 (2R)` monitoring plus `EOD_TRAIL` strictly restricted to `15:10–15:25 IST` to avoid morning shakeouts.

### 4. Long-Web Multibagger Engine (`long_web/`)
- **Strict Read-Only Coupling:** Reads `data/ohlcv_cache.db` and `data/raw/sec_bhavdata_full_*.csv` read-only into its own isolated `long_web/data/multibagger.db`.
- **Universe Gate:** `SERIES == EQ`, non-ETF, `20D Median Turnover >= ₹10 Cr`, `Market Cap >= ₹1,000 Cr`.
- **10 Forensic Kill-Switches (with BFSI Exemption Branch):** Checks 3Y CFO/PAT, receivables bloat, Other Income/PBT, Effective Tax Rate anomalies, repeated exceptional items, promoter pledge/drop, dilution/leverage/interest coverage, Reg 30 auditor/forensic/fraud/CIRP filings (with NCLAT set-aside awareness), NSE ASM/GSM/ESM surveillance stages, and operator volume traps.
- **4-Track Discovery Classifier (Non-Exclusive):**
  - **Track A (6–18M):** Earnings & Margin Inflection (`OPM` expansion, `Core PAT >= +35%`, `OLR >= 1.5`).
  - **Track B (6–18M):** Young Growth / Institutional Discovery (`< 36M` listed, post-IPO MF lock-in handoff aware).
  - **Track C (6–18M):** Capex Commissioning / Order Book / Tailwind.
  - **Track D (3–5Y):** Core QGLP Compounders (`ROCE >= 20%`, BFSI `ROE/ROA` branch, 3Y CAGRs, low debt).
- **Run-Rate Valuation & Blow-Off Bubble Ceilings:** Computes Q4-seasonality-blended `RR_PE`, `RR_PEG`, `RR_EV_EBITDA`, and `EV/RR_Sales` with hard bubble ceilings (e.g., `Track A RR_PE > 85x`, `Track B EV/S > 18x`, `Track C EV/EB > 50x`).
- **Smart-Money Footprint (Pillar 2):** Parses NSE SHP XBRL XML (with automatic public **Screener.in fallback** for stale/PTT stocks like `MCX`), nets out HFT bulk deals, discounts passive MSCI/Nifty rebalances, and caps saturated ownership (`> 88%`).
- **Sector & Macro Pulse (Pillar 5):** `W-FRI`-aligned Weekly Mansfield RS vs `^CRSLDX` (fallback `^NSEI`), Basic Industry 30W/52W cluster breadth, Reg 30 order velocity, PIB RSS policy check, and commodity spreads (`CL=F`, `HG=F`, `INR=X`).
- **Pillar 6 Automated PDF Deep-Dossier (`long_web/pdf_dossier.py`):** Caches NSE Investor Presentations / Concall Transcripts by `(symbol, seq_id)` in `llm_dossiers`, prioritizes guidance/capex/order-book/risk pages via `pypdf`, and grades a full **100-point composite score** (including `Say-Do Ratio`) with Gemini while filtering out 1-page website-link stubs.
- **Weekly Stage-2 & Dual-Horizon Exits (`long_web/weekly_tech.py`):** 7 weekly entry gates, cross-sectional RS percentile rank, O'Neil Climax Top detector, `30W SMA` 2-week breach (Tracks A/B/C), and `40W SMA` 3-week breach (Track D).

---

## Telegram Bot Guide (Plain English)

| Command | Example | What It Does |
| :--- | :--- | :--- |
| `/status` | `/status` | Plain market mood, watched breakout stocks, and open trades with live P&L. |
| `/buy` | `/buy MCX 4185 2` | Logs a new open trade and replies with exact GTT Safety SL, EOD Trail, and 2R Target. |
| `/add` | `/add MCX 4250 1` | Logs pyramiding/averaging and recalculates average entry + safer trailed SL. |
| `/sl` | `/sl MCX 4050 4120` | Updates Hard SL (and optional 3:15 PM EOD Trail SL). |
| `/sell` | `/sell MCX 4663 1` (or `all`) | Logs partial/full exit to `signal_ledger.db`, shows net P&L, and suggests breakeven SL. |
| `/sim` | `/sim ANANDRATHI` | Runs 3-year breakout simulation & Snake Score with plain verdict + proof stats. |
| `/paper` | `/paper on` / `off` | Toggles `[PRACTICE / OBSERVATION MODE]` banner on alerts. |
| `/help` | `/help` | Shows quick command list anytime. |

**Alert Badges:**
- `👀 EARLY WATCH` — Crossed trigger; wait 5–10 mins for confirmation.
- `🟢 FINAL CALL — GOOD TO BUY` — Confirmed breakout (with chart photo, size, GTT levels, and proof).
- `🐍 FAKEOUT CANCELLED` — Slipped back below trigger; trap avoided.
- `⚠️ SKIP — GAP-UP TRAP` — Opened/spiked above Max Chase; do not chase.
- `🔴 EXIT NOW` — Intraday Hard SL hit; exit immediately.
- `🎯 PROFIT TARGET HIT` — Target 1 (2R) hit; book 50% & move GTT SL to buy price.
- `🟠 3:15 PM EXIT` — Closing weak below EOD Trail floor (checked 15:10–15:25 IST only).
- `🕸️ LONG-WEB MULTIBAGGER RADAR` — Sunday Top 2 conviction dossiers + sector leaders + exit warnings.

---

## Project Structure

```text
WebSwinger/
├── web_digest.py                 # Daily EOD swing digest entrypoint
├── web_swing/                    # Daily Short-Term Swing Engine
│   ├── ai_grader.py              # Multimodal chart + prompt Gemini auditor
│   ├── catalyst_enricher.py      # Filing & order-value context enricher
│   ├── catalyst_filter.py        # Reg 30 catalyst grading
│   ├── chart_generator.py        # Daily + Weekly candlestick chart PNGs
│   ├── chartink_client.py        # Optional Chartink scan adapter
│   ├── gate1_filter.py           # Liquidity, EQ, price-band & surveillance gate
│   ├── live_watcher.py           # 2-stage Anti-Snake watcher & Telegram bot loop
│   ├── market_mood.py            # Live Nifty / VIX / A-D / sector mood engine
│   ├── market_regime.py          # Daily Nifty regime filter
│   ├── native_scanner.py         # Zero-touch 8-setup native scanner
│   ├── news_fetcher.py           # Macro & headline fetcher
│   ├── notifier.py               # Telegram sender & evening heartbeat
│   ├── nse_client.py             # NSE API wrapper with archive fallbacks
│   ├── ohlcv_cache.py            # Incremental SQLite OHLCV cache
│   ├── position_manager.py       # Sizing math & positions.csv helpers
│   ├── screener_client.py        # Optional Screener.in filter adapter
│   ├── signal_ledger.py          # SQLite trade & signal performance ledger
│   ├── stock_simulator.py        # 3Y backtester & Snake Score
│   ├── technical_filter.py       # ATR, EMA/SMA & pivot extension checks
│   └── telegram_commands.py      # Two-way Telegram slash-command handler
├── long_web/                     # Isolated Multibagger & Positional Engine
│   ├── config/mb_config.json     # Thresholds, BFSI keywords, sector map, TTLs
│   ├── data_collector.py         # Read-only OHLCV + NSE/yfinance/Screener SHP
│   ├── db.py                     # SQLite schema (incl. llm_dossiers cache)
│   ├── forensics.py              # 10 kill-switches + BFSI exemption branch
│   ├── institutional.py          # Smart-money score, HFT netter & passive filter
│   ├── mb_scanner.py             # Long-Web CLI orchestrator & Markdown radar
│   ├── mb_telegram.py            # Sunday digest HTML formatter & sender
│   ├── pdf_dossier.py            # NSE PDF extractor + Gemini Pillar 6 grader
│   ├── sector_macro.py           # Mansfield RS, cluster breadth, PIB & macro
│   ├── tracks_and_valuation.py   # Tracks A/B/C/D + Run-Rate Val & bubble caps
│   └── weekly_tech.py            # 7 weekly gates, Climax Top & 30W/40W exits
├── config/
│   ├── ai_config.json            # Gemini model fallback chain & delays
│   ├── nse_holidays.json         # Market holiday calendar
│   ├── risk.json                 # Capital, risk/trade, heat & observation mode
│   ├── scans.json                # Scan definitions
│   ├── secrets.example.json      # Safe template (copy to secrets.json)
│   └── secrets.json              # [IGNORED] Local API keys & Telegram tokens
├── data/
│   ├── positions.example.csv     # Header-only template
│   └── ...                       # [IGNORED] Live DBs, alerts, CSVs & raw NSE files
├── scripts/
│   ├── setup_web_tasks.ps1       # Register daily WebSwinger Windows tasks
│   ├── remove_web_tasks.ps1      # Remove daily WebSwinger tasks
│   ├── setup_longweb_tasks.ps1   # Register Long-Web nightly & Sunday tasks
│   ├── remove_longweb_tasks.ps1  # Remove Long-Web tasks
│   └── cleanup_legacy_tasks.ps1  # Remove any old SwingEngine_* tasks
├── requirements.txt
└── README.md
```

---

## Quick Start & Setup

### 1. Clone & Create Virtual Environment
```powershell
git clone <your-repo-url> WebSwinger
cd WebSwinger
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

### 2. Configure Secrets & Templates
```powershell
Copy-Item config\secrets.example.json config\secrets.json
Copy-Item data\positions.example.csv data\positions.csv
```
Edit `config\secrets.json` with your:
- `gemini_api_key` (Google AI Studio)
- `telegram_bot_token` (from `@BotFather`)
- `telegram_chat_id` (your Telegram numeric chat ID)

### 3. Manual Smoke Tests
```powershell
# Register Telegram slash-command menu & send pinnable quick guide
.\.venv\Scripts\python.exe web_swing\telegram_commands.py --setup-menu

# Run Daily EOD Swing Digest (generates charts, AI audit & evening Telegram heartbeat)
.\.venv\Scripts\python.exe web_digest.py --days 3

# Dry-run Live Watcher with simulated price (zero Telegram spam)
.\.venv\Scripts\python.exe web_swing\live_watcher.py --once --dry-run --simulate-mood BULLISH --simulate-price MCX=4195

# Run Long-Web Multibagger scan on targeted symbols (dry-run Telegram)
.\.venv\Scripts\python.exe long_web\mb_scanner.py --symbols WELCORP MCX LAURUSLABS --dry-run-telegram
```

### 4. Enable Unattended Windows Scheduled Tasks (Optional)
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_web_tasks.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\setup_longweb_tasks.ps1
# If migrating from legacy SwingEngine_* task names:
powershell -ExecutionPolicy Bypass -File .\scripts\cleanup_legacy_tasks.ps1
```
All task scripts resolve the repository root dynamically via `Split-Path -Parent $PSScriptRoot`.

---

## Automated Daily & Weekly Schedule (IST)

| Task Name | Schedule (IST) | Command | Purpose |
| :--- | :--- | :--- | :--- |
| `WebSwinger_MorningWatcher` | Mon–Fri `09:10` | `web_swing\live_watcher.py` | Wakes silently, sends heartbeat at `09:30`, polls every 5m & handles Telegram commands until `15:25`. |
| `WebSwinger_EveningDigest` | Mon–Fri `20:00` | `web_digest.py --days 3` | Updates OHLCV cache, scans liquid NSE stocks, runs 3Y simulator + charts + AI audit. |
| `WebSwinger_LongWeb_Nightly` | Mon–Sat `20:30` | `long_web\mb_scanner.py --batch-size 40` | Silently rotates fundamentals, SHP XBRL, Reg 30 & scoring across ~643 liquid stocks. |
| `WebSwinger_LongWeb_SundayDigest` | Sun `10:00` | `long_web\mb_scanner.py --batch-size 20 --send-weekly-digest` | Refreshes batch, grades Top 5 PDF dossiers (cached), sends Sunday Telegram Radar. |

*(Keep the laptop plugged in and locked — `StartWhenAvailable` is enabled on all tasks.)*

---

## Risk Disclaimer

WebSwinger is an **educational research, screening, and alerting tool** for personal study of Indian equities. It is **not** SEBI-registered investment advice, does not place automated trades, and provides no guarantee of returns. Always verify corporate filings, exchange circulars, and live market prices independently before risking real capital.
