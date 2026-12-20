"""Headless Daily + Weekly dark-mode candlestick chart generator using mplfinance."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any, Optional

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import mplfinance as mpf
import pandas as pd
import yfinance as yf

from .technical_filter import _extract_ticker_df

SANITY_MAX_DAILY_JUMP = 0.25


def _build_dark_style() -> Any:
    mc = mpf.make_marketcolors(
        up="#22c55e",
        down="#ef4444",
        edge="inherit",
        wick="inherit",
        volume="inherit",
    )
    return mpf.make_mpf_style(
        base_mpf_style="nightclouds",
        marketcolors=mc,
        facecolor="#131722",
        figcolor="#131722",
        gridcolor="#2a2e39",
        gridstyle="--",
        y_on_right=True,
        rc={
            "font.family": "DejaVu Sans",
            "axes.labelcolor": "#d1d4dc",
            "xtick.color": "#9ca3af",
            "ytick.color": "#9ca3af",
            "axes.edgecolor": "#2a2e39",
            "figure.titleweight": "bold",
            "axes.titleweight": "bold",
        },
    )


def _prepare_ohlcv_df(raw: pd.DataFrame, yf_ticker: str) -> pd.DataFrame:
    """Flatten MultiIndex, enforce DatetimeIndex, and cast OHLCV strictly to float."""
    if isinstance(raw, pd.DataFrame) and not raw.empty:
        if isinstance(raw.columns, pd.MultiIndex):
            df = _extract_ticker_df(raw, yf_ticker)
        else:
            df = raw.copy()
    else:
        return pd.DataFrame()

    if df.empty:
        return pd.DataFrame()

    df.columns = [str(c).strip() for c in df.columns]
    for col in ("Open", "High", "Low", "Close"):
        if col not in df.columns:
            return pd.DataFrame()

    if "Volume" not in df.columns:
        df["Volume"] = 0.0

    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    df.index = pd.to_datetime(df.index, errors="coerce")
    df = df[df.index.notna()]
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]

    for col in ("Open", "High", "Low", "Close", "Volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)

    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df = df[(df["Open"] > 0) & (df["High"] > 0) & (df["Low"] > 0) & (df["Close"] > 0)]
    df["Volume"] = df["Volume"].fillna(0.0).clip(lower=0.0)
    return df


def _check_sanity(symbol: str, daily_df: pd.DataFrame) -> Optional[str]:
    if daily_df.empty or len(daily_df) < 20:
        return f"Insufficient daily bars ({len(daily_df)})"

    recent = daily_df["Close"].tail(252)
    pct_jumps = recent.pct_change().abs().dropna()
    if not pct_jumps.empty:
        max_jump = float(pct_jumps.max())
        if math.isfinite(max_jump) and max_jump > SANITY_MAX_DAILY_JUMP:
            jump_dt = pct_jumps.idxmax().strftime("%Y-%m-%d")
            return f"Single-day jump {max_jump * 100:.1f}% (>25%) on {jump_dt}; likely unadjusted split/bonus"
    return None


def _apply_right_axis_and_tags(
    ax_price: Any,
    ax_vol: Any,
    n_bars: int,
    view: pd.DataFrame,
    line_specs: list[tuple[str, Optional[float], str]],
) -> None:
    """Place Y-axes on right, pad right margin, ensure hlines fit, and add right-edge price tags."""
    ax_price.yaxis.tick_right()
    ax_price.yaxis.set_label_position("right")
    if ax_vol is not None:
        ax_vol.yaxis.tick_right()
        ax_vol.yaxis.set_label_position("right")

    ax_price.set_xlim(-0.8, n_bars + 4.5)
    if ax_vol is not None:
        ax_vol.set_xlim(-0.8, n_bars + 4.5)

    valid_lines: list[tuple[str, float, str]] = []
    for label, val, col in line_specs:
        if val is not None and math.isfinite(float(val)):
            valid_lines.append((label, float(val), col))

    low_min = float(view["Low"].min())
    high_max = float(view["High"].max())
    all_ys = [low_min, high_max] + [v for _, v, _ in valid_lines]
    y_min = min(all_ys)
    y_max = max(all_ys)
    span = max(y_max - y_min, max(high_max * 0.05, 1.0))
    ax_price.set_ylim(y_min - 0.04 * span, y_max + 0.09 * span)

    # Sort descending so close tags can nudge cleanly without overlapping
    valid_lines.sort(key=lambda item: item[1], reverse=True)
    placed_ys: list[float] = []
    eff_span = (y_max + 0.09 * span) - (y_min - 0.04 * span)
    for label, val, col in valid_lines:
        va = "center"
        x_pos = 0.996
        for py in placed_ys:
            if abs(py - val) / eff_span < 0.042:
                x_pos = 0.905 if x_pos > 0.95 else 0.996
                va = "top"
        placed_ys.append(val)
        ax_price.text(
            x_pos,
            val,
            f" {label} ₹{val:.0f} ",
            transform=ax_price.get_yaxis_transform(),
            ha="right",
            va=va,
            fontsize=7.5,
            fontweight="bold",
            color="#0b0f19",
            bbox=dict(boxstyle="round,pad=0.16", facecolor=col, edgecolor="none", alpha=0.90),
            zorder=6,
        )


def _render_daily_chart(
    symbol: str,
    daily_df: pd.DataFrame,
    cand: dict[str, Any],
    tech: dict[str, Any],
    out_path: Path,
    style: Any,
) -> None:
    full = daily_df.copy()
    full["EMA10"] = full["Close"].ewm(span=10, adjust=False).mean()
    full["EMA20"] = full["Close"].ewm(span=20, adjust=False).mean()
    full["SMA50"] = full["Close"].rolling(50).mean()
    full["SMA150"] = full["Close"].rolling(150).mean()
    full["SMA200"] = full["Close"].rolling(200).mean()
    full["VolMA20"] = full["Volume"].rolling(20).mean()

    view = full.tail(125).copy()
    addplots = []
    ma_specs = [
        ("EMA10", "10E", "#22d3ee", 1.1),
        ("EMA20", "20E", "#facc15", 1.1),
        ("SMA50", "50S", "#3b82f6", 1.2),
        ("SMA150", "150S", "#f97316", 1.2),
        ("SMA200", "200S", "#ef4444", 1.3),
    ]
    legend_handles: list[Line2D] = []
    for col, short_lbl, color, width in ma_specs:
        if view[col].notna().sum() >= 2:
            addplots.append(mpf.make_addplot(view[col], color=color, width=width))
            legend_handles.append(Line2D([0], [0], color=color, lw=width + 0.5, label=short_lbl))

    has_vol = bool((view["Volume"] > 0).any())
    if has_vol and view["VolMA20"].notna().sum() >= 2:
        addplots.append(mpf.make_addplot(view["VolMA20"], panel=1, color="#facc15", width=1.0))

    line_specs: list[tuple[str, Optional[float], str]] = [
        ("60D Piv", tech.get("pivot_high_60d"), "#22c55e"),
        ("1.5x SL", tech.get("sl_1_5x_atr"), "#f97316"),
        ("2.0x SL", tech.get("sl_2_0x_atr"), "#ef4444"),
    ]
    hlines_vals: list[float] = []
    hlines_colors: list[str] = []
    for _, val, col in line_specs:
        if val is not None and math.isfinite(float(val)):
            hlines_vals.append(float(val))
            hlines_colors.append(col)

    close_val = cand.get("close") or float(view["Close"].iloc[-1])
    d20 = tech.get("dist_20ema_pct")
    d50 = tech.get("dist_50sma_pct")
    atr_p = tech.get("atr_14_pct")
    deliv = cand.get("deliv_pct")
    score = cand.get("score", "-")
    from_52w = tech.get("from_52w_hi_pct")
    vol_ratio = tech.get("vol_20d_ratio")
    rsi14 = tech.get("rsi14")
    stage2_ok = tech.get("stage2_ok", "NO")

    d20_s = f"{d20:+.1f}%" if d20 is not None else "N/A"
    d50_s = f"{d50:+.1f}%" if d50 is not None else "N/A"
    atr_s = f"{atr_p:.1f}%" if atr_p is not None else "N/A"
    del_s = f"{deliv:.1f}%" if deliv is not None else "N/A"
    hi52_s = f"{from_52w:+.1f}%" if from_52w is not None else "N/A"
    vol_r_s = f"{vol_ratio:.2f}x" if vol_ratio is not None else "N/A"
    rsi_s = f"{rsi14:.1f}" if rsi14 is not None else "N/A"

    title = (
        f"{symbol} Daily | ₹{close_val:.2f} | 20E {d20_s} / 50S {d50_s} | "
        f"ATR {atr_s} | Deliv {del_s} | S{score}"
    )

    plot_kwargs: dict[str, Any] = {
        "type": "candle",
        "style": style,
        "volume": has_vol,
        "figsize": (13.5, 7.8),
        "returnfig": True,
    }
    if addplots:
        plot_kwargs["addplot"] = addplots
    if hlines_vals:
        plot_kwargs["hlines"] = {
            "hlines": hlines_vals,
            "colors": hlines_colors,
            "linestyle": "--",
            "linewidths": 1.0,
        }

    try:
        fig, axes = mpf.plot(view, **plot_kwargs)
        ax_price = axes[0]
        ax_vol = axes[2] if (has_vol and len(axes) > 2) else None

        fig.suptitle(title, x=0.5, y=0.975, color="#f3f4f6", fontsize=11.5, fontweight="bold")
        fig.subplots_adjust(left=0.03, right=0.90, top=0.91, bottom=0.07)

        _apply_right_axis_and_tags(ax_price, ax_vol, len(view), view, line_specs)

        if ax_vol is not None and has_vol:
            max_vol = float(view["Volume"].max())
            avg20 = (
                float(view["VolMA20"].dropna().iloc[-1])
                if view["VolMA20"].notna().any()
                else float(view["Volume"].tail(20).mean())
            )
            latest_vol = float(view["Volume"].iloc[-1])
            vol_cap = min(max_vol * 1.15, max(avg20 * 4.5, latest_vol * 1.25))
            if vol_cap > 0:
                ax_vol.set_ylim(0.0, vol_cap)
                if max_vol > vol_cap:
                    ax_vol.text(
                        0.008,
                        0.92,
                        f"Vol scaled (spike {max_vol / 1e6:.1f}M clipped)",
                        transform=ax_vol.transAxes,
                        ha="left",
                        va="top",
                        fontsize=7.5,
                        color="#9ca3af",
                    )

        if legend_handles:
            ax_price.legend(
                handles=legend_handles,
                loc="upper left",
                bbox_to_anchor=(0.008, 0.985),
                ncol=len(legend_handles),
                frameon=True,
                facecolor="#0b0f19",
                edgecolor="#334155",
                framealpha=0.86,
                labelcolor="#e5e7eb",
                fontsize=8.0,
                handlelength=1.2,
                columnspacing=0.9,
                borderpad=0.35,
            )

        hud_lines = [
            f"Stage-2: {stage2_ok} | 20E/50S: {d20_s}/{d50_s} | 52W Hi: {hi52_s}",
            f"Vol/20D: {vol_r_s} | RSI(14): {rsi_s} | ATR%: {atr_s} | Deliv: {del_s}",
        ]
        ax_price.text(
            0.010,
            0.905 if legend_handles else 0.975,
            "\n".join(hud_lines),
            transform=ax_price.transAxes,
            ha="left",
            va="top",
            fontsize=8.0,
            color="#e5e7eb",
            family="monospace",
            bbox=dict(
                boxstyle="round,pad=0.35",
                facecolor="#0b0f19",
                edgecolor="#334155",
                alpha=0.86,
            ),
            zorder=7,
        )

        fig.savefig(
            str(out_path),
            dpi=130,
            bbox_inches="tight",
            pad_inches=0.20,
            facecolor="#131722",
        )
    finally:
        plt.close("all")


def _render_weekly_chart(
    symbol: str,
    daily_df: pd.DataFrame,
    cand: dict[str, Any],
    tech: dict[str, Any],
    out_path: Path,
    style: Any,
) -> None:
    weekly = (
        daily_df.resample("W-FRI")
        .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
        .dropna(subset=["Open", "High", "Low", "Close"])
    )
    if weekly.empty or len(weekly) < 10:
        return

    weekly["SMA10W"] = weekly["Close"].rolling(10).mean()
    weekly["SMA30W"] = weekly["Close"].rolling(30).mean()
    weekly["SMA40W"] = weekly["Close"].rolling(40).mean()

    view = weekly.tail(104).copy()
    addplots = []
    legend_handles: list[Line2D] = []
    for col, short_lbl, color, width in (
        ("SMA10W", "10W", "#22d3ee", 1.1),
        ("SMA30W", "30W", "#f97316", 1.2),
        ("SMA40W", "40W", "#ef4444", 1.3),
    ):
        if view[col].notna().sum() >= 2:
            addplots.append(mpf.make_addplot(view[col], color=color, width=width))
            legend_handles.append(Line2D([0], [0], color=color, lw=width + 0.5, label=short_lbl))

    pivot = tech.get("pivot_high_60d")
    piv_s = f"₹{pivot:.2f}" if pivot is not None else "N/A"
    title = f"{symbol} Weekly (10W/30W/40W SMA) | 60D Pivot {piv_s} | Score S{cand.get('score', '-')}"
    has_vol = bool((view["Volume"] > 0).any())

    plot_kwargs: dict[str, Any] = {
        "type": "candle",
        "style": style,
        "volume": has_vol,
        "figsize": (13.5, 7.2),
        "returnfig": True,
    }
    if addplots:
        plot_kwargs["addplot"] = addplots
    if pivot is not None and math.isfinite(float(pivot)):
        plot_kwargs["hlines"] = {
            "hlines": [float(pivot)],
            "colors": ["#22c55e"],
            "linestyle": "--",
            "linewidths": 1.0,
        }

    try:
        fig, axes = mpf.plot(view, **plot_kwargs)
        ax_price = axes[0]
        ax_vol = axes[2] if (has_vol and len(axes) > 2) else None

        fig.suptitle(title, x=0.5, y=0.975, color="#f3f4f6", fontsize=11.5, fontweight="bold")
        fig.subplots_adjust(left=0.03, right=0.90, top=0.90, bottom=0.07)

        _apply_right_axis_and_tags(
            ax_price,
            ax_vol,
            len(view),
            view,
            [("60D Piv", pivot, "#22c55e")],
        )

        if legend_handles:
            ax_price.legend(
                handles=legend_handles,
                loc="upper left",
                bbox_to_anchor=(0.008, 0.985),
                ncol=len(legend_handles),
                frameon=True,
                facecolor="#0b0f19",
                edgecolor="#334155",
                framealpha=0.86,
                labelcolor="#e5e7eb",
                fontsize=8.0,
                handlelength=1.2,
                columnspacing=0.9,
                borderpad=0.35,
            )

        fig.savefig(
            str(out_path),
            dpi=130,
            bbox_inches="tight",
            pad_inches=0.20,
            facecolor="#131722",
        )
    finally:
        plt.close("all")


def generate_sniper_charts(
    sniper_candidates: list[dict[str, Any]],
    tech_map: dict[str, dict[str, Any]],
    run_date: date,
    charts_root: Path | str = Path("reports/charts"),
) -> dict[str, dict[str, Any]]:
    """Render dark-mode Daily + Weekly PNG charts for Top-8 Sniper candidates."""
    if not sniper_candidates:
        return {}

    out_dir = Path(charts_root) / f"{run_date:%Y-%m-%d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.png"):
        stale.unlink(missing_ok=True)

    symbols = [c["symbol"] for c in sniper_candidates]
    yf_tickers = [f"{s}.NS" for s in symbols]
    try:
        raw_batch = yf.download(
            tickers=yf_tickers,
            period="3y",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False,
            multi_level_index=False if len(yf_tickers) == 1 else True,
        )
    except Exception as exc:
        print(f"      -> Warning: Chart batch download failed: {exc}")
        return {}

    style = _build_dark_style()
    generated: dict[str, dict[str, Any]] = {}

    for cand, yf_t in zip(sniper_candidates, yf_tickers):
        sym = cand["symbol"]
        tech = tech_map.get(sym) or {}

        df_daily = _prepare_ohlcv_df(raw_batch, yf_t)
        if df_daily.empty:
            try:
                single_raw = yf.download(
                    yf_t,
                    period="3y",
                    interval="1d",
                    auto_adjust=False,
                    progress=False,
                    multi_level_index=False,
                )
                df_daily = _prepare_ohlcv_df(single_raw, yf_t)
            except Exception:
                df_daily = pd.DataFrame()

        sanity_err = _check_sanity(sym, df_daily)
        if sanity_err:
            print(f"      -> Chart skip [{sym}]: {sanity_err}")
            generated[sym] = {"daily": None, "weekly": None, "skipped": sanity_err}
            continue

        daily_path = out_dir / f"{sym}_daily.png"
        weekly_path = out_dir / f"{sym}_weekly.png"
        try:
            _render_daily_chart(sym, df_daily, cand, tech, daily_path, style)
            _render_weekly_chart(sym, df_daily, cand, tech, weekly_path, style)
            generated[sym] = {
                "daily": daily_path if daily_path.exists() else None,
                "weekly": weekly_path if weekly_path.exists() else None,
                "skipped": None,
            }
        except Exception as exc:
            print(f"      -> Chart error [{sym}]: {exc}")
            generated[sym] = {"daily": None, "weekly": None, "skipped": str(exc)}

    return generated
