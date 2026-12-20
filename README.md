<!--
  🕷️ If you're inspecting the raw Markdown... J. Jonah Jameson sent you, didn't he?
  "Anyone can wear the mask. You could wear the mask." — Earth-1610
-->

<div align="center">

# 🕷️ WebSwinger
### *Your Friendly Neighborhood NSE Equity Swing & Multibagger Desk*

![Earth-616](https://img.shields.io/badge/Universe-Earth--616--NSE-e23636?style=for-the-badge)
![Budget](https://img.shields.io/badge/Data%20Cost-%E2%82%B90%2Fmonth-2ea44f?style=for-the-badge)
![Segment](https://img.shields.io/badge/Segment-Cash%20Only%20(No%20F%26O)-1f6feb?style=for-the-badge)
![Runtime](https://img.shields.io/badge/Runs%20On-Android%20Termux%20%7C%20Windows-8957e5?style=for-the-badge)

> *"With great leverage comes great ruin — so this desk runs 100% cash-segment only, zero automated order execution, and human-in-the-loop confirmation."* — **Uncle Ben's Risk Rule**

</div>

---

## 🕸️ What Is WebSwinger?

**WebSwinger** is a fully automated, `₹0`-data-cost Indian equity (NSE) research and alerting desk that runs silently 24/7 on a spare Android phone (or Windows PC) and streams **Plain-English Summary + Proof** briefings straight to Telegram.

No noisy dashboards. No broker auto-execution. Just two calibrated web-shooters doing the heavy lifting while you focus on your day job.

```text
                       ┌───────────────────────────────────────┐
                       │        🕷️ WEBSWINGER DESK (IST)       │
                       │   Android Termux (Ubuntu) / Windows   │
                       └───────────────────┬───────────────────┘
                                           │
               ┌───────────────────────────┴───────────────────────────┐
               ▼                                                       ▼
┌─────────────────────────────────────┐         ┌─────────────────────────────────────┐
│   CARTRIDGE 1: web_swing/           │         │   CARTRIDGE 2: long_web/            │
│   Quick-Release Swing Web (3-15d)   │         │   High-Tensile Multibagger Web      │
├─────────────────────────────────────┤         ├─────────────────────────────────────┤
│ • 8:00 PM Native EOD Scanner        │         │ • 8:30 PM Nightly 40-Stock Batch    │
│ • 730+ Liquid NSE SQLite Cache      │         │ • 10 BFSI-Aware Forensic Checks     │
│ • 3Y "Snake Score" Stock Simulator  │         │ • 4-Track Inflection & QGLP Scoring │
│ • 2-Stage Spider-Sense Live Watcher │         │ • NSE Concall/PPT PDF LLM Dossier   │
│ • Nifty/VIX/A-D Risk-Off Gate       │         │ • Sunday 10:00 AM Multibagger Radar │
└──────────────────┬──────────────────┘         └──────────────────┬──────────────────┘
                   └───────────────────────┬───────────────────────┘
                                           ▼
                   ┌───────────────────────────────────────────────┐
                   │   📱 KAREN HUD (Telegram Bot — 2-Way Control) │
                   │   Plain Summary on Top • Compact Proof Below  │
                   └───────────────────────────────────────────────┘
```

---

## ⚡ Dual Web-Fluid Architecture

### 1. Cartridge 1 — `web_swing/` + `web_digest.py` (Daily Swing Engine)
Built to catch clean institutional breakouts and dodge intraday traps before they bite:

* **Zero-Touch Native EOD Scanner (`native_scanner.py`):** Maintains an incremental local SQLite OHLCV cache across ~734 liquid NSE stocks and hunts Minervini Trend Template leaders across 8 setups (`RADAR-RS`, `SW-VCP`, `SW-DARVAS`, `SW-NOSUPPLY`, `SW-POCKET`, `SW-MAUR`, `SW-BREAKOUT`, `SW-EP`) with `RSNHBP` and `TIGHT3` boosters.
* **3-Year Stock DNA Simulator (`stock_simulator.py`):** Backtests every candidate's own 3-year behavior with 0.70% Indian friction/slippage and splits Bull vs. Bear Nifty regimes into `CLEAN RUNNER`, `SELECTIVE`, or `HIGH-SNAKE`.
* **Spider-Sense 2-Stage Live Watcher (`live_watcher.py`):**
  * Skips the chaotic 9:15–9:30 AM opening bell noise.
  * **Stage 1 (`👀 EARLY WATCH`):** *Spider-Sense is tingling* — stock crossed the trigger, bot enters a 5–10 min observation window (anti-spam capped to 1 ping/day).
  * **Mysterio Illusion Filter (`🐍 FAKEOUT CANCELLED`):** If price slips back under the trigger during the check, the illusion is called out and skipped.
  * **Stage 2 (`🟢 FINAL CALL`):** Confirmed hold with VWAP, closing range, RVOL, sector tailwind, and live Nifty/VIX/A-D `RISK_OFF` circuit breaker—delivered with a daily chart and exact GTT stop-loss, position size, and Target 1 levels.

### 2. Cartridge 2 — `long_web/` (Multibagger & Inflection Engine)
Built for 6–18 month positional big movers and 3–5 year structural compounders:

* **Liquidity Floor:** Strictly filters out illiquid microcaps (`Market Cap >= ₹1,000 Cr`, `ADV >= ₹10 Cr`).
* **Oscorp-Grade Forensics (`forensics.py`):** 10 BFSI-aware accounting kill-switches (pledged shares, cash-flow divergence, receivables bloat, governance red flags) to reject landmines early.
* **4-Track Discovery & Run-Rate Valuation (`tracks_and_valuation.py`):** Evaluates Earnings/Margin Inflection (`Track A`), Young Growth (`Track B`), Capex/Order Book (`Track C`), and Core QGLP Compounders (`Track D`) using forward run-rate multiples (`RR_PE`, `RR_PEG`, `RR_EV_EBITDA`) and blow-off bubble ceilings.
* **Sector Mansfield RS & Institutional Footprints (`sector_macro.py`, `institutional.py`):** Ranks leading NSE sectors/industries and tracks quarterly FII/DII/promoter accumulation.
* **Automated Concall & PPT Dossier (`pdf_dossier.py`):** Fetches official NSE corporate filings and scores thesis quality, execution track record (*Say-Do Ratio*), and key risks on a 100-point rubric.

---

## 📱 Telegram HUD (Plain-English First, Proof Below)

Every alert follows a **two-tier briefing** format: what happened and what to do in plain English at the top, followed by a compact `📋 Proof` strip at the bottom.

| Command | Action |
| :--- | :--- |
| `/status` | Live market mood, watched triggers, open trades, and portfolio heat |
| `/sim <SYMBOL>` | On-demand 3-year historical DNA & fakeout check for any NSE stock |
| `/buy <SYMBOL> <QTY> <PRICE>` | Log a real trade into your local ledger and arm automated SL/Target tracking |
| `/add <SYMBOL> <QTY> <PRICE>` | Pyramid / average into an existing open position |
| `/sl <SYMBOL> <PRICE>` | Manually trail or tighten your safety stop-loss |
| `/sell <SYMBOL> <QTY> <PRICE>` | Log partial or full profit booking / exit |
| `/paper` | Check practice/observation mode status |
| `/help` | Show quick command cheat sheet |

---

## ⏰ The Daily Bugle Edition (Automated Schedule — IST)

| Time (IST) | Days | Job | What Happens |
| :--- | :--- | :--- | :--- |
| **09:10** | Mon–Fri | `watcher` | Boots live watcher, verifies NSE holiday calendar, sends 9:30 AM Morning Heartbeat, monitors entries & exits until 3:25 PM |
| **20:00** | Mon–Fri | `digest` | Refreshes 734-stock EOD cache, runs native swing scans + 3Y simulator, preps next day's watchlist |
| **20:30** | Mon–Sat | `mb_night` | Deep-scans 40-stock Long-Web multibagger batch (forensics, valuation, NSE filings) |
| **10:00** | Sun | `mb_sun` | Publishes the **Weekly Multibagger Radar** (leading sectors + top conviction picks) to Telegram |

---

## 🗂️ Suit Blueprint (Project Structure)

```text
web-swinger/
├── web_digest.py                 # Daily swing digest orchestrator
├── web_swing/                    # Short-term swing engine (scanner, watcher, simulator, Telegram HUD)
├── long_web/                     # Multibagger engine (forensics, 4-track valuation, PDF dossier, weekly radar)
├── config/
│   ├── ai_config.json            # LLM model routing & rubric settings
│   ├── nse_holidays.json         # Official NSE market holiday guard
│   ├── risk.json                 # Position sizing, max heat & observation-mode switches
│   ├── scans.json                # Native scan parameters
│   └── secrets.example.json      # Safe template (copy -> secrets.json locally)
├── data/
│   └── positions.example.csv     # Trade ledger header template
├── scripts/
│   ├── setup_web_tasks.ps1       # Windows Task Scheduler installers
│   ├── setup_longweb_tasks.ps1
│   └── termux/                   # Android Termux + Ubuntu proot-distro runner, boot hook & IST crontab
└── docs/
    └── ANDROID_TERMUX_DEPLOY.md  # Full spare-phone 24/7 pocket-server deployment guide
```

> **🔒 Secret Identity Protocol:** `config/secrets.json`, `data/positions.csv`, `data/active_alerts.json`, SQLite caches (`*.db`), charts, and logs are strictly `.gitignore`d and never touch GitHub.

---

## 🚀 Quick Start

### Option A: 24/7 Pocket Server on a Spare Android Phone (Recommended — `₹0` Residential IP)
Running WebSwinger on an old Android phone plugged in on home Wi-Fi keeps your residential Indian IP (NSE-friendly) and frees your main laptop completely.

1. Install **Termux** & **Termux:Boot** from F-Droid, disable Battery Optimization, lock Termux in Recent Apps, and disable Android's Phantom Process Killer via ADB.
2. Follow the complete step-by-step runbook in **[`docs/ANDROID_TERMUX_DEPLOY.md`](docs/ANDROID_TERMUX_DEPLOY.md)**, then run:
   ```bash
   bash ~/web-swinger/scripts/termux/install_termux.sh
   ```

### Option B: Windows PC Setup
```powershell
git clone [https://github.com/prajjwalsingh11/web-swinger.git](https://github.com/prajjwalsingh11/web-swinger.git)
cd web-swinger
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# Add your local API keys & Telegram credentials (never committed)
Copy-Item config\secrets.example.json config\secrets.json

# Run a dry-run smoke test
.\.venv\Scripts\python.exe web_swing\live_watcher.py --once --dry-run

# Register all 4 Windows Scheduled Tasks
powershell -ExecutionPolicy Bypass -File .\scripts\setup_web_tasks.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\setup_longweb_tasks.ps1
```

---

<details>
<summary>🕸️ <b>Suit Protocol: Activate Instant Kill Mode? (Click to inspect)</b></summary>

<br>

> **Karen:** *"Instant Kill Mode disabled. Over-trading, chasing extended gaps, and F&O revenge trades have been permanently locked out of this suit."*
>
> **Training Wheels Protocol (`observation_mode: true`):** Enabled by default until you verify live alerts and explicitly flip it off in `config/risk.json`.
>
> **Pizza Time Rule:** If the market mood flashes `RISK_OFF`, close the charts, grab a slice, and protect your capital.

</details>

---

## ⚠️ Disclaimer

WebSwinger is a personal research, screening, and alerting framework built for educational and analytical workflows. It does **not** place trades automatically and does **not** constitute SEBI-registered investment advice. Always verify filings, liquidity, and risk before deploying capital.

<!-- 🍕 "Pizza time." — Earth-96283 -->
