<!--
  // DIY BUILD LOG — QUEENS -> NOIDA
  // No lab, no funding, just a spare phone, home Wi-Fi, and math.
  // "Come on, Spider-Man..."
-->

<div align="center">

# 🕷️ WebSwinger
### *Your Friendly Neighborhood NSE Equity Swing & Multibagger Desk*

![Phase](https://img.shields.io/badge/Chapter-Brand%20New%20Day-b11313?style=for-the-badge)
![HUD](https://img.shields.io/badge/HUD-E.V.%20Telegram%20Link-1b3b6f?style=for-the-badge)
![Budget](https://img.shields.io/badge/Data%20Cost-%E2%82%B90%2Fmonth-2ea44f?style=for-the-badge)
![Segment](https://img.shields.io/badge/Segment-NSE%20Cash%20Only-1f6feb?style=for-the-badge)
![Runtime](https://img.shields.io/badge/Runs%20On-Android%20Termux%20%7C%20Windows-6f42c1?style=for-the-badge)

> *"You know what's cooler than magic? Math."* — **Peter Parker**
>
> *No paid institutional feeds. No automated order bots. Just a hand-built, `₹0`-cost NSE research and alert desk stitched together to run 24/7 on a spare Android phone.*

</div>

---

## 🕸️ Overview — Staying Close to the Ground

Starting over from scratch teaches you what actually matters. You don't need a multi-million-dollar terminal to beat noisy markets—just clean code, verifiable math, a spare phone plugged into home Wi-Fi, and the discipline to stay close to the ground.

**WebSwinger** is a fully automated, cash-segment-only Indian equity (NSE) research and alerting desk running continuously on an unused Android device (via Termux + Ubuntu `proot-distro`) or a Windows PC. Every Telegram alert leads with a **Plain-English Summary** and tucks the verifiable numbers into a compact **`📋 Proof`** line right underneath—while keeping trade execution 100% human-in-the-loop.

```text
                       ┌───────────────────────────────────────────┐
                       │         🕷️ WEBSWINGER DESK (IST)          │
                       │    Spare Android Phone (Termux/Ubuntu)    │
                       │      Hand-Built Residential Node (₹0)     │
                       └─────────────────────┬─────────────────────┘
                                             │
               ┌─────────────────────────────┴─────────────────────────────┐
               ▼                                                           ▼
┌─────────────────────────────────────────┐   ┌─────────────────────────────────────────┐
│  CARTRIDGE 01: web_swing/               │   │  CARTRIDGE 02: long_web/                │
│  Tactical Swing Web-Shooters (3–15d)    │   │  High-Tensile Long Web (6m–5y)          │
├─────────────────────────────────────────┤   ├─────────────────────────────────────────┤
│ • 8:00 PM Native EOD Scanner            │   │ • 8:30 PM Nightly 40-Stock Deep Batch   │
│ • 734-Stock Local SQLite OHLCV Cache    │   │ • 10 BFSI-Aware Forensic Kill-Switches  │
│ • 3-Year Historical "Snake" Simulator   │   │ • 4-Track Inflection & QGLP Valuation   │
│ • 2-Stage Peter-Tingle Live Watcher     │   │ • Automated NSE Concall/PPT LLM Dossier │
│ • Illusion / Fakeout Filter (Mysterio)  │   │ • Weekly Stage-2 & Dual-Horizon Exits   │
│ • Live Nifty/VIX/A-D Risk-Off Gate      │   │ • Sunday 10:00 AM Multibagger Radar     │
└────────────────────┬────────────────────┘   └────────────────────┬────────────────────┘
                     └──────────────────────┬──────────────────────┘
                                            ▼
                     ┌─────────────────────────────────────────────┐
                     │       📱 E.V. HUD (Telegram 2-Way Bot)      │
                     │    Plain Summary First • Proof Below        │
                     └─────────────────────────────────────────────┘
```

---

## ⚡ Dual Web-Fluid Formula

Different markets call for different tensile strength. WebSwinger splits short-term breakout trading and multi-quarter compounding into two clean, non-overlapping engines:

### 1. Cartridge 01 — `web_swing/` + `web_digest.py` *(Short-Term Swing Engine)*
Hand-calibrated for clean institutional breakouts, exact risk sizing, and dodging intraday traps before they snap shut:

* **Zero-Touch Native EOD Scanner (`native_scanner.py` + `web_digest.py`):** Runs every weekday at 8:00 PM IST, incrementally maintaining a local SQLite OHLCV cache (~734 liquid NSE stocks) and screening Minervini 8-Point Trend Template leaders across 8 institutional setups (`RADAR-RS`, `SW-VCP`, `SW-DARVAS`, `SW-NOSUPPLY`, `SW-POCKET`, `SW-MAUR`, `SW-BREAKOUT`, `SW-EP`) plus `RSNHBP` and `TIGHT3` boosters.
* **3-Year Stock DNA Simulator (`stock_simulator.py`):** Tests each stock's own 3-year breakout track record with 0.70% Indian friction/slippage, splitting Bull vs. Bear Nifty regimes into `CLEAN RUNNER`, `SELECTIVE`, or `HIGH-SNAKE`.
* **2-Stage Peter-Tingle Live Watcher (`live_watcher.py`):**
  * **Opening-Bell Patience:** Ignores the chaotic 9:15–9:30 AM opening bell completely.
  * **Stage 1 — Early Warning (`👀 EARLY WATCH`):** Pings once when a stock crosses its trigger and opens a 5–10 minute confirmation window *(anti-spam capped to 1 ping per stock per day)*.
  * **Seeing Through the Illusions (`🐍 FAKEOUT CANCELLED`):** Just like fighting Mysterio's drones on Tower Bridge—never trust a flashy green candle at face value. If price slips back below the trigger during the observation window, the fakeout is flagged and dropped.
  * **Stage 2 — Confirmed Entry (`🟢 FINAL CALL`):** Fires with an attached daily chart only after proving VWAP hold, closing range strength, RVOL, and sector tailwinds—complete with buy zone, max chase ceiling, exact share quantity, GTT stop-loss, Target 1, and 3:15 PM trail floor.
* **Market Mood Guard (`market_mood.py`):** Watches live Nifty trend, India VIX, and Advance-Decline breadth. When the whole city's on fire, the `RISK_OFF` circuit breaker pauses new breakouts automatically so you don't swing into a wall.

### 2. Cartridge 02 — `long_web/` *(6–18 Month Inflections & 3–5 Year Compounders)*
Built for patient, fundamentals-first conviction where the numbers have to check out down to the last decimal:

* **Hard Liquidity Floor:** Strictly excludes illiquid microcaps (`Market Cap >= ₹1,000 Cr` and `Average Daily Turnover >= ₹10 Cr`).
* **Chemistry-Lab Forensics (`forensics.py`):** Checks the actual formula underneath the hype—10 BFSI-aware accounting kill-switches scanning promoter pledges, CFO-to-EBITDA divergence, receivables bloat, equity dilution, and governance red flags.
* **Mirror-Dimension Math (`tracks_and_valuation.py`):** Pure geometry and run-rate valuation (`RR_PE`, `RR_PEG`, `RR_EV_EBITDA`) with blow-off bubble ceilings across 4 tracks: Earnings/Margin Inflection (`Track A`), Young Growth (`Track B`), Capex/Order-Book Expansion (`Track C`), and Core QGLP Compounders (`Track D`).
* **Sector Mansfield RS & Institutional Footprints (`sector_macro.py`, `institutional.py`):** Ranks leading NSE sectors/basic industries and tracks quarterly FII, DII, and promoter accumulation clusters.
* **Police-Scanner Filing Intelligence (`pdf_dossier.py`):** Listens straight to official NSE corporate filings (investor presentations and earnings call transcripts) and grades thesis durability, management execution (*Say-Do Ratio*), and key risks on a 100-point rubric.
* **Weekly Stage-2 Proof & Exits (`weekly_tech.py`):** Keeps watchlist candidates staged until weekly breakout confirmation passes, backed by Climax Top detection and Dual-Horizon (30-Week vs. 40-Week) trailing exits.

---

## 📱 E.V. — Suit HUD & Telegram Commands

Think of **E.V.** as the home-coded successor to **Karen**—calm, clear, and built from scratch to give you the answer in plain English first, with the verifiable **`📋 Proof`** strip tucked underneath (trigger, RVOL, VWAP, sector strength, 3Y win rate, or valuation multiples).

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

Every job is pinned to `Asia/Kolkata` (`CRON_TZ=Asia/Kolkata`) and guarded by `config/nse_holidays.json` so nothing fires on NSE market holidays.

| Time (IST) | Days | Job | Function |
| :--- | :--- | :--- | :--- |
| **09:10** | Mon–Fri | `watcher` | Boots live watcher, checks NSE holiday calendar, fires 9:30 AM Morning Heartbeat, monitors entries & exits through 3:25 PM |
| **20:00** | Mon–Fri | `digest` | Refreshes 734-stock EOD cache, runs native swing scans + 3Y simulator, preps next day's watchlist |
| **20:30** | Mon–Sat | `mb_night` | Quietly scans a 40-stock `long_web` multibagger batch (forensics, valuation, NSE PDF filings) |
| **10:00** | Sun | `mb_sun` | Compiles and sends the **Weekly Multibagger Radar** (strongest sectors + top conviction picks) to Telegram |

---

## 🗂️ Suit Blueprint (Project Structure)

```text
web-swinger/
├── web_digest.py                 # 8:00 PM EOD swing orchestrator
├── web_swing/                    # Cartridge 01: Daily swing scanner, live watcher, 3Y simulator, E.V. HUD
├── long_web/                     # Cartridge 02: Forensics, 4-track valuation, NSE PDF dossier, weekly radar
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

> **🔒 Secret Identity (`.gitignore`):** Everyone sees the work; nobody sees who's behind the mask. `config/secrets.json`, `data/positions.csv`, `data/active_alerts.json`, local SQLite databases (`*.db`), charts, and logs are strictly git-ignored and never leave your own hardware.

---

## 🚀 Deployment

### Option A: 24/7 Pocket Server on a Spare Android Phone *(Recommended — `₹0` Residential IP)*
Running WebSwinger on an unused Android phone on home Wi-Fi keeps your clean Indian residential IP (avoiding cloud datacenter NSE `403` blocks), uses ~2W of power, and frees your laptop completely.

1. Install **Termux** and **Termux:Boot** from F-Droid, set Battery Optimization to *No restrictions*, lock Termux in Recent Apps, and disable Android's Phantom Process Killer via ADB.
2. Follow the complete setup and reboot-recovery runbook in **[`docs/ANDROID_TERMUX_DEPLOY.md`](docs/ANDROID_TERMUX_DEPLOY.md)**, then activate all schedules in one command:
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
<summary>🕸️ <b>Suit Protocols & Safety Locks (Expand)</b></summary>

<br>

* **Training Wheels Protocol (`observation_mode: true`):** Enabled by default in `config/risk.json`—just like Karen's safety lock. Every live alert is tagged `[PRACTICE / OBSERVATION MODE]` until you verify real-world behavior and deliberately unlock live sizing.
* **The E.D.I.T.H. Lesson (`AUTO_EXECUTE = DISABLED`):** Handing unchecked strike authority to an automated system never ends well. Auto-execution is permanently disabled at the architecture level—no broker API keys, no automated orders, no F&O leverage.
* **Zero-Dependency Discipline:** *"If you're nothing without this suit, then you shouldn't have it."* The engine filters noise and verifies math, but position sizing, stop-loss discipline, and final execution stay 100% yours.
* **The Responsibility Rule:** *"When you can do the things that I can, but you don't, and then the bad things happen, they happen because of you."* In trading terms: when the hard stop-loss hits, you honor it—no excuses, no averaging down.

</details>

---

## ⚠️ Disclaimer

WebSwinger is a personal quantitative research, screening, and alerting framework built for educational and analytical workflows. It does **not** execute trades automatically and does **not** constitute SEBI-registered investment advice. Always verify corporate filings, liquidity, and downside risk independently before deploying capital.

<!--
  // "With great power, there must also come great responsibility."
  // A Brand New Day starts at 09:10 IST.
-->
