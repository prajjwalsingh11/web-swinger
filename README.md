<!--
  // STARK-LEGACY-CHECKSUM: 0x0BB8 (3000)
  // HARDWARE: Spare Android phone + home Wi-Fi. Built in a bedroom with a box of scraps.
  // BENCH CHECK: One chipped donut-shop paper cup. One anti-static mat, tonal probe, and micro-tools.
  // "If you're nothing without the paid terminal, then you shouldn't have it."
-->

<div align="center">

# 🕷️ WebSwinger
### *Self-Built NSE Equity Swing & Multibagger Desk*

![Universe](https://img.shields.io/badge/Node-Earth--616--NSE-b11313?style=for-the-badge)
![Protocol](https://img.shields.io/badge/Phase-Brand%20New%20Day-1b3b6f?style=for-the-badge)
![HUD](https://img.shields.io/badge/Interface-E.V.%20Telegram%20HUD-0d1117?style=for-the-badge)
![Budget](https://img.shields.io/badge/Data%20Stack-%E2%82%B90%2Fmonth-2ea44f?style=for-the-badge)
![Segment](https://img.shields.io/badge/Segment-Cash%20Only%20(No%20F%26O)-1f6feb?style=for-the-badge)
![Runtime](https://img.shields.io/badge/Host-Android%20Termux%20%7C%20Windows-6f42c1?style=for-the-badge)

> *"What, do you think you have an anti-static mat, a tonal probe, and micro-tools?"*
>
> *No Stark satellites. No E.D.I.T.H. auto-strikes. No paid institutional terminals. Just a hand-engineered, `₹0`-cost NSE research and alert desk running 24/7 on a spare Android phone.*

</div>

---

## 🕸️ Overview — The Mark I Principle

When the billionaire infrastructure is gone, all that remains is the engineering.

**WebSwinger** is a fully automated, cash-segment-only Indian equity (NSE) research and alerting desk that runs continuously on an unused Android phone (via Termux + Ubuntu `proot-distro`) or a Windows machine. Every briefing delivered to Telegram uses a **Plain-English Summary First, Compact Proof Below** layout—giving you verifiable numbers without clutter, while keeping order execution 100% human-in-the-loop.

```text
                       ┌───────────────────────────────────────────┐
                       │         🕷️ WEBSWINGER DESK (IST)          │
                       │    Spare Android Phone (Termux/Ubuntu)    │
                       │     Mark I Residential Node (₹0/mo)       │
                       └─────────────────────┬─────────────────────┘
                                             │
               ┌─────────────────────────────┴─────────────────────────────┐
               ▼                                                           ▼
┌─────────────────────────────────────────┐   ┌─────────────────────────────────────────┐
│  MODE 01: MECHANICAL  (web_swing/)      │   │  MODE 02: STAGE-3 FUNNEL  (long_web/)   │
│  Precision Tactical Swing (3–15 Days)   │   │  High-Tensile Multibagger (6m–5y)       │
├─────────────────────────────────────────┤   ├─────────────────────────────────────────┤
│ • 8:00 PM Native EOD Scanner            │   │ • 8:30 PM Nightly 40-Stock Deep Batch   │
│ • 734-Stock Local SQLite OHLCV Cache    │   │ • D.O.D.C. 10 Forensic Kill-Switches    │
│ • 3-Year Historical "Snake" Simulator   │   │ • 4-Track Inflection & QGLP Valuation   │
│ • 2-Stage Spider-Sense Live Watcher     │   │ • Automated NSE Concall/PPT LLM Dossier │
│ • Mysterio B.A.R.F. Fakeout Filter      │   │ • Weekly Stage-2 & Dual-Horizon Exits   │
│ • Banner Inhibitor (RISK_OFF Gate)      │   │ • Sunday 10:00 AM Multibagger Radar     │
└────────────────────┬────────────────────┘   └────────────────────┬────────────────────┘
                     └──────────────────────┬──────────────────────┘
                                            ▼
                     ┌─────────────────────────────────────────────┐
                     │       📱 E.V. HUD (Telegram 2-Way Bot)      │
                     │    Plain Summary on Top • Proof Below       │
                     └─────────────────────────────────────────────┘
```

---

## ⚡ Dual-Mode Architecture

Just as mechanical web-shooters and Stage-3 organic webbing serve different fights and never fire simultaneously, WebSwinger separates short-term tactical entries from long-horizon structural compounding into two non-overlapping engines:

### 1. Mode 01 — `web_swing/` + `web_digest.py` *(Mechanical Web-Shooters — 3–15d Swing)*
Calibrated for crisp institutional breakouts, exact risk sizing, and rapid threat rejection:

* **Zero-Touch Native EOD Scanner (`native_scanner.py` + `web_digest.py`):** Runs every weekday at 8:00 PM IST, incrementally maintaining a local SQLite OHLCV cache (~734 liquid NSE stocks) and screening Minervini 8-Point Trend Template leaders across 8 institutional setups (`RADAR-RS`, `SW-VCP`, `SW-DARVAS`, `SW-NOSUPPLY`, `SW-POCKET`, `SW-MAUR`, `SW-BREAKOUT`, `SW-EP`) plus `RSNHBP` and `TIGHT3` boosters.
* **3-Year Stock DNA Simulator (`stock_simulator.py`):** Backtests each candidate's own 3-year breakout track record with 0.70% Indian friction/slippage, splitting Bull vs. Bear Nifty regimes into `CLEAN RUNNER`, `SELECTIVE`, or `HIGH-SNAKE`.
* **2-Stage Spider-Sense Live Watcher (`live_watcher.py`):**
  * **Opening-Bell Discipline:** Completely ignores 9:15–9:30 AM opening chaos.
  * **Stage 1 — Spider-Sense (`👀 EARLY WATCH`):** Pings once when a stock crosses its trigger and starts a 5–10 minute observation window *(strictly capped at 1 ping per symbol per day—zero choppy spam)*.
  * **Mysterio B.A.R.F. Illusion Filter (`🐍 FAKEOUT CANCELLED`):** Exposes manufactured intraday spikes—if price falls back under the trigger during the check, the illusion is flagged and skipped.
  * **Stage 2 — Confirmed Call (`🟢 FINAL CALL`):** Fires with an attached daily chart only after confirming VWAP hold, closing range strength, RVOL, and sector tailwinds—complete with buy zone, max chase cap, exact share quantity, GTT stop-loss, Target 1, and 3:15 PM trail floor.
* **Banner Inhibitor (`market_mood.py`):** Continuously monitors Nifty trend, India VIX, and Advance-Decline breadth. Whenever systemic volatility mutates out of control, the `RISK_OFF` circuit breaker suppresses new breakouts automatically before FOMO takes over.

### 2. Mode 02 — `long_web/` *(Stage-3 Funnel Web — 6–18m Inflections & 3–5y Compounders)*
Built to catch multi-quarter structural shifts and hold asymmetric winners without premature exits:

* **Hard Liquidity Floor:** Strictly excludes illiquid microcaps (`Market Cap >= ₹1,000 Cr` and `Average Daily Turnover >= ₹10 Cr`).
* **D.O.D.C. Forensic Containment (`forensics.py`):** 10 BFSI-aware accounting kill-switches inspecting promoter pledges, CFO-to-EBITDA divergence, receivables bloat, equity dilution, and governance red flags—looking past surface labels to expose hidden liabilities (`V-MAX` discipline).
* **4-Track Discovery & Run-Rate Valuation (`tracks_and_valuation.py`):** Evaluates Earnings/Margin Inflection (`Track A`), Young Growth (`Track B`), Capex/Order-Book Expansion (`Track C`), and Core QGLP Compounders (`Track D`) via forward run-rate multiples (`RR_PE`, `RR_PEG`, `RR_EV_EBITDA`) with blow-off bubble ceilings.
* **Sector Mansfield RS & Institutional Footprints (`sector_macro.py`, `institutional.py`):** Ranks leading NSE sectors/basic industries and tracks quarterly FII, DII, and promoter accumulation clusters.
* **Automated Concall & PPT Intelligence (`pdf_dossier.py`):** Fetches official NSE corporate filings (investor presentations and earnings transcripts) and grades thesis durability, management execution (*Say-Do Ratio*), and key risks on a 100-point rubric.
* **Weekly Stage-2 Structure & Dual-Horizon Exits (`weekly_tech.py`):** Keeps watchlist picks in staging until weekly breakout confirmation passes, backed by Climax Top detection and Dual-Horizon (30-Week vs. 40-Week) trailing exits.

---

## 📱 E.V. — Suit HUD & Telegram Commands

Built from scratch in the spirit of J.A.R.V.I.S. and Karen—without the corporate tether. Every alert puts a **plain-English summary** at the top and a verifiable **`📋 Proof`** strip underneath (trigger, RVOL, VWAP, sector strength, 3Y win rate, or valuation multiples).

| Command | Action |
| :--- | :--- |
| `/status` | Live market mood, watched triggers, open trades, and current portfolio heat |
| `/sim <SYMBOL>` | On-demand 3-year historical DNA, fakeout rate, and Bull/Bear win rate for any NSE stock |
| `/buy <SYMBOL> <QTY> <PRICE>` | Log a confirmed cash-segment entry and arm automated SL/Target tracking |
| `/add <SYMBOL> <QTY> <PRICE>` | Record a pyramid/scale-in addition to an existing position |
| `/sl <SYMBOL> <PRICE>` | Manually adjust or trail your safety stop-loss |
| `/sell <SYMBOL> <QTY> <PRICE>` | Log a partial or full exit and calculate realized P&L |
| `/paper` | Check Training Wheels (`observation_mode`) status |
| `/help` | Show HUD command reference |

---

## ⏰ Patrol Schedule (Automated — IST)

All jobs are locked to `Asia/Kolkata` (`CRON_TZ=Asia/Kolkata`) and guarded by `config/nse_holidays.json` so nothing misfires on exchange holidays.

| Time (IST) | Days | Job | Function |
| :--- | :--- | :--- | :--- |
| **09:10** | Mon–Fri | `watcher` | Boots live watcher, checks NSE holiday calendar, fires 9:30 AM Morning Heartbeat, tracks entries & exits through 3:25 PM |
| **20:00** | Mon–Fri | `digest` | Refreshes 734-stock EOD cache, runs native swing scans + 3Y simulator, preps next day's watchlist |
| **20:30** | Mon–Sat | `mb_night` | Quietly processes a 40-stock `long_web` multibagger batch (forensics, valuation, NSE PDF filings) |
| **10:00** | Sun | `mb_sun` | Compiles and delivers the **Weekly Multibagger Radar** (strongest sectors + top conviction picks) to Telegram |

---

## 🗂️ Suit Blueprint (Project Structure)

```text
web-swinger/
├── web_digest.py                 # 8:00 PM EOD swing orchestrator
├── web_swing/                    # Mode 01: Daily swing scanner, live watcher, 3Y simulator, E.V. HUD
├── long_web/                     # Mode 02: Forensics, 4-track valuation, NSE PDF dossier, weekly radar
├── config/
│   ├── ai_config.json            # LLM model routing & scoring rubric settings
│   ├── nse_holidays.json         # Official NSE market holiday calendar
│   ├── risk.json                 # Position sizing, max portfolio heat & Training Wheels toggle
│   ├── scans.json                # Native technical scan rules
│   └── secrets.example.json      # Safe template (copy -> config/secrets.json locally)
├── data/
│   └── positions.example.csv     # Trade ledger header template
├── scripts/
│   ├── setup_web_tasks.ps1       # Windows Task Scheduler installers
│   ├── setup_longweb_tasks.ps1
│   └── termux/                   # Android Termux + Ubuntu proot-distro runner, boot script & IST crontab
└── docs/
    └── ANDROID_TERMUX_DEPLOY.md  # Full spare-phone pocket-server deployment & recovery runbook
```

> **🕯️ The Sanctum Spell (Zero-Trace Privacy):** Everyone sees the suit; nobody knows who is behind the mask. `config/secrets.json`, `data/positions.csv`, `data/active_alerts.json`, local SQLite databases (`*.db`), charts, and logs are strictly `.gitignore`d and never touch version control.

---

## 🚀 Deployment

### Option A: 24/7 Pocket Server on a Spare Android Phone *(Recommended — `₹0` Residential IP)*
Running WebSwinger on an unused Android phone on home Wi-Fi preserves a clean Indian residential IP (avoiding datacenter NSE `403` blocks), sips ~2W of power, and frees your primary workstation completely.

1. Install **Termux** and **Termux:Boot** from F-Droid, set Battery Optimization to *No restrictions*, lock Termux in Recent Apps, and disable Android's Phantom Process Killer via ADB.
2. Follow the complete runbook in **[`docs/ANDROID_TERMUX_DEPLOY.md`](docs/ANDROID_TERMUX_DEPLOY.md)**, then install the runner, boot hook, and IST crontab in one command:
   ```bash
   bash ~/web-swinger/scripts/termux/install_termux.sh
   ```

### Option B: Windows PC Deployment
```powershell
git clone [https://github.com/prajjwalsingh11/web-swinger.git](https://github.com/prajjwalsingh11/web-swinger.git)
cd web-swinger
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# Populate local API keys & Telegram credentials (strictly git-ignored)
Copy-Item config\secrets.example.json config\secrets.json

# Verify with an offline dry-run
.\.venv\Scripts\python.exe web_swing\live_watcher.py --once --dry-run

# Register all 4 Windows Scheduled Tasks
powershell -ExecutionPolicy Bypass -File .\scripts\setup_web_tasks.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\setup_longweb_tasks.ps1
```

---

<details>
<summary>⚙️ <b>E.V. System Diagnostics // Build 0x0BB8 (Expand)</b></summary>

<br>

* **Training Wheels Protocol (`observation_mode: true`):** Enabled by default in `config/risk.json`. Every live signal carries `[PRACTICE / OBSERVATION MODE]` until execution behavior is verified live and you manually unlock full sizing.
* **E.D.I.T.H. Override (`AUTO_EXECUTE = DISABLED`):** Permanently locked out at the architecture level. *"A power like yours in the hands of a child is an impossible burden."* No broker API keys, no automated orders, no F&O leverage—every rupee requires deliberate human confirmation.
* **Banner Inhibitor (`RISK_OFF` Gate):** Suppresses breakout entries automatically when Nifty breadth fractures or India VIX spikes.
* **Proof Verification (`📋 Proof`):** Inherited from the original mentor's rule—never trust a headline without verifiable underlying math.
* **Sanctum Wipe (`.gitignore`):** Zero tokens, zero personal P&L, zero local databases exposed in Git.

</details>

---

## ⚠️ Disclaimer

WebSwinger is a personal quantitative research, screening, and alerting framework built for educational and analytical workflows. It does **not** execute trades automatically and does **not** constitute SEBI-registered investment advice. Always verify corporate filings, liquidity, and downside risk independently before deploying capital.

<!--
  // DIAGNOSTIC_SIGNATURE: PROOF_OF_HEART // 0x0BB8
  // STATUS: Brand New Day. Patrol starts 09:10 IST.
-->
