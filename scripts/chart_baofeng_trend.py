"""宝丰能源（600989.SH）市值与业绩趋势图。

数据来源：
- 市值：fuyao `weekly` 周线收盘价 × 总股本（§1 总市值 ÷ 收盘价 推得 7,267.39 百万股，按当前股本近似）
- 业绩：data_pack_market.md §3 合并利润表「营业收入」；2026 年为前三季累计（非年化）

运行：.venv\\Scripts\\python.exe scripts\\chart_baofeng_trend.py
"""

from __future__ import annotations

import os
from datetime import datetime

os.environ.setdefault("NO_PROXY", "*")

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Patch

OUT = r"output\600989.SH_宝丰能源\宝丰能源_市值与业绩趋势图.png"

# 总股本（百万股）：§1 总市值 1,524.70 亿元 ÷ 20.98 元 = 7,267.39 百万股
TOTAL_SHARES_MM = 7267.39

# 营业收入（百万元），§3；2026 为 9M 累计
REVENUE = [
    ("2021-12-31", 23_299.94),
    ("2022-12-31", 28_429.85),
    ("2023-12-31", 29_135.51),
    ("2024-12-31", 32_982.89),
    ("2025-12-31", 48_037.59),
]
REVENUE_9M = ("2026-09-30", 47_087.86)

BG = "#23272b"
FG = "#d7dde2"
GRID = "#4a5157"
BAR = "#3f86c6"
BAR_9M = "#7fb2dd"
LINE = "#f0c04a"


def _cjk_font() -> FontProperties | None:
    for path in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ):
        if os.path.exists(path):
            return FontProperties(fname=path)
    return None


def load_weekly() -> pd.DataFrame:
    from fuyao import FuyaoProvider

    prov = FuyaoProvider()
    w = prov.safe_call("weekly", ts_code="600989.SH")
    w = w.copy()
    w["trade_date"] = pd.to_datetime(w["trade_date"], format="%Y%m%d")
    w["close"] = pd.to_numeric(w["close"], errors="coerce")
    w = w.dropna(subset=["close"]).sort_values("trade_date")
    w["mcap_yi"] = w["close"] * TOTAL_SHARES_MM / 100.0  # 百万元 → 亿元：/100
    return w


def main() -> None:
    fp = _cjk_font()
    w = load_weekly()

    fig, ax = plt.subplots(figsize=(11.5, 5.8), dpi=200)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)

    # ---- 左轴：营业收入（柱）----
    xs = [datetime.strptime(d, "%Y-%m-%d") for d, _ in REVENUE]
    ys = [v / 100.0 for _, v in REVENUE]  # 百万元 → 亿元
    ax.bar(xs, ys, width=200, color=BAR, edgecolor="none", zorder=2,
           label="营业收入（亿元）")
    x9, y9 = datetime.strptime(REVENUE_9M[0], "%Y-%m-%d"), REVENUE_9M[1] / 100.0
    ax.bar([x9], [y9], width=200, color=BAR_9M, edgecolor="white",
           linewidth=0.6, hatch="/", zorder=2)

    for x, y in zip(xs, ys):
        ax.annotate(f"{y:,.0f}", (x, y), textcoords="offset points", xytext=(0, -6),
                    ha="center", va="top", color="#ffffff", fontsize=8,
                    fontproperties=fp, zorder=6)
    ax.annotate(f"{y9:,.0f}", (x9, y9), textcoords="offset points", xytext=(0, -6),
                ha="center", va="top", color="#1f3d5a", fontsize=8,
                fontproperties=fp, zorder=6)

    # ---- 右轴：市值（折线）----
    ax2 = ax.twinx()
    ax2.plot(w["trade_date"], w["mcap_yi"], color=LINE, linewidth=1.9,
             zorder=3, label="市值（亿元）")
    ax2.fill_between(w["trade_date"], w["mcap_yi"], color=LINE, alpha=0.10,
                     zorder=1)

    last_d, last_v = w["trade_date"].iloc[-1], w["mcap_yi"].iloc[-1]
    ax2.scatter([last_d], [last_v], s=26, color="#ffffff", zorder=4,
                edgecolors=LINE, linewidths=1.4)
    ax2.annotate(f"{last_v:,.0f} 亿元", (last_d, last_v),
                 textcoords="offset points", xytext=(10, 14), ha="left",
                 va="bottom", color=LINE, fontsize=9, fontproperties=fp,
                 bbox=dict(boxstyle="round,pad=0.25", fc=BG, ec="none", alpha=0.85))

    # ---- 轴样式 ----
    ax.set_xlim(datetime(2020, 1, 1), datetime(2027, 3, 1))
    ax.set_ylim(0, max(max(ys), y9) * 1.22)
    ax2.set_ylim(0, w["mcap_yi"].max() * 1.18)
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y/%m"))
    ax.xaxis.set_minor_locator(mdates.MonthLocator(bymonth=(7,)))
    plt.setp(ax.get_xticklabels(), rotation=45, ha="right", rotation_mode="anchor")

    for a in (ax, ax2):
        a.tick_params(colors=FG, labelsize=8.5)
        a.grid(axis="y", color=GRID, linestyle="--", linewidth=0.6, alpha=0.55)
        a.set_axisbelow(True)
    for spine in ("top", "bottom", "left", "right"):
        ax.spines[spine].set_color(GRID)
        ax2.spines[spine].set_color(GRID)
    ax2.spines["top"].set_visible(False)
    for lbl in ax.get_xticklabels() + ax.get_yticklabels() + ax2.get_yticklabels():
        lbl.set_fontproperties(fp)

    ax.set_ylabel("营业收入（亿元）", color=FG, fontsize=9.5, fontproperties=fp)
    ax2.set_ylabel("市值（亿元）", color=LINE, fontsize=9.5, fontproperties=fp)
    ax.set_title("宝丰能源 市值与业绩趋势图", color="#ffffff", fontsize=15,
                 pad=14, fontproperties=fp, fontweight="bold")

    # ---- 图例 ----
    handles = [
        Patch(facecolor=BAR, edgecolor="none", label="营业收入（亿元）"),
        Patch(facecolor=BAR_9M, edgecolor="white", hatch="//",
              label="2026 前三季营收（未年化）"),
        plt.Line2D([], [], color=LINE, linewidth=1.9, label="市值（亿元，周线）"),
    ]
    leg = ax.legend(handles=handles, loc="upper center",
                    bbox_to_anchor=(0.5, -0.20), ncol=3, frameon=False,
                    fontsize=9)
    for text in leg.get_texts():
        text.set_color(FG)
        text.set_fontproperties(fp)

    fig.text(0.01, 0.012,
             "数据来源：同花顺金融数据（fuyao）周线收盘 × 总股本 7,267.39 百万股（按当前股本近似，未还原历史股本变动）；"
             "营收取自 data_pack_market.md §3。2026 年为前三季累计，与其他年度不可直接比。",
             color="#9aa4ab", fontsize=6.6, ha="left", fontproperties=fp)

    fig.subplots_adjust(left=0.075, right=0.925, top=0.90, bottom=0.24)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    fig.savefig(OUT, facecolor=fig.get_facecolor(), dpi=200)
    plt.close(fig)
    print(f"saved: {OUT}")
    print(f"weeks={len(w)} range={w['trade_date'].min().date()}~{w['trade_date'].max().date()}")
    print(f"mcap: min={w['mcap_yi'].min():.0f} max={w['mcap_yi'].max():.0f} last={last_v:.0f}")


if __name__ == "__main__":
    main()
