"""烟蒂初筛（全市场 T0/T2 快筛）— v2.0-rc。

v1.7 的单股分析很贵（WebSearch + PDF + 定性模块），初筛的职责是把全市场 5567 只
压缩到「值得进入单股分析」的候选名单。两段式设计控制请求量：

  Stage 1（零请求，读快照缓存）：PB ≤ pb_max 且 close > 0 → 入围
  Stage 2（1 请求/只，TTL 缓存 168h）：逐股资产负债表 → T0/T2 资产垫判定

资产垫口径与单股指标包（scripts/cigarbutt_metrics.py）**完全一致**——直接复用
同一批纯函数，两处的数字必须可互查。初筛只做 [COMPUTABLE] 的事：兑现逻辑、
Fact Check、股息可持续性全部留给单股分析，这里不做。

产出 ``output/cigarbutt_screen.md``。数据边界见文末「口径与边界」。
"""

import argparse
import os
import sys
from typing import Any, Dict, List, Optional

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cigarbutt_metrics import (  # noqa: E402
    _to_float,
    cash_pool,
    net_cash_proxy,
    t0_nav,
    t1_bounds,
    t2_nav,
    t2_nav_wide,
    tier_status,
)
from format_utils import format_number  # noqa: E402

# 与 screener_core 的当日快照缓存共用同一个 key/TTL，命中同一天已拉取的快照
SNAPSHOT_TTL_SECONDS = 18 * 3600
BALANCE_TTL_SECONDS = 168 * 3600  # 财务报表与 collector 同档
DEFAULT_PB_MAX = 0.5

# 资产垫等级的排序键（T0 最优先）
_TIER_ORDER = {"T0": 0, "T2": 1}
_MISSING_COLUMNS = (
    "ts_code", "end_date", "money_cap", "accounts_receiv",
    "total_cur_assets", "total_liab", "total_assets",
)


def stage1_filter(snapshot: pd.DataFrame, pb_max: float = DEFAULT_PB_MAX) -> pd.DataFrame:
    """Stage 1：快照快筛。PB ≤ pb_max 且 close > 0；PB 缺失的股票不入围
    （缺失不是破净——不知道 PB 的股票交给单股分析，不冒充候选）。
    北交所（.BJ）默认排除，与 FUYAO_ENABLE_BJ=0 的项目边界一致。"""
    if snapshot.empty:
        return snapshot
    pb = pd.to_numeric(snapshot["pb"], errors="coerce")
    close = pd.to_numeric(snapshot["close"], errors="coerce")
    mask = (pb.notna() & (pb <= pb_max) & (close > 0)
            & ~snapshot["ts_code"].astype(str).str.endswith(".BJ"))
    return snapshot[mask].copy()


def fetch_balance(client: Any, ts_code: str) -> Optional[pd.DataFrame]:
    """单股资产负债表（TTL 缓存 168h，与 collector 同档）。"""
    return client._cached_call("balancesheet", ts_code=ts_code, fields=",".join(_MISSING_COLUMNS))


def fetch_quote(client: Any, ts_code: str) -> Optional[pd.DataFrame]:
    """单股 daily_basic。

    全市场快照的 ``total_share`` 整列无源（0/5567 非空），但单股查询有值
    （fuyao_selfcheck 已验证）——所以 Stage 2 每个入围者补这一次请求。"""
    return client._cached_call("daily_basic", ts_code=ts_code,
                               fields="ts_code,trade_date,close,pb,total_share")


def build_row(snap: Dict[str, Any], bs: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """用与单股指标包相同的纯函数计算一行的资产垫指标。"""
    price = _to_float(snap.get("close"))
    shares = (_to_float(snap.get("total_share")) or 0) * 1e4  # 万股 → 股
    row: Dict[str, Any] = {
        "ts_code": snap.get("ts_code"),
        "name": snap.get("name", ""),
        "industry": snap.get("industry", ""),
        "price": price,
        "pb": _to_float(snap.get("pb")),
        "st_flag": "ST" in str(snap.get("name", "")),
        "bs_period": "",
        "cash": None,
        "total_liab": None,
        "t0": None,
        "t2": None,
        "t2_wide": None,
        "tier": "无资产垫等级",
        "net_cash": None,
    }
    if not shares:
        # 无股本则 NAV 无从谈起——如实标缺失，不得静默产出「无资产垫等级」
        row["tier"] = "数据缺失（无股本）"
        if bs is not None and not bs.empty:
            latest = bs.sort_values("end_date", ascending=False).iloc[0]
            row["bs_period"] = str(latest.get("end_date", ""))
            row["cash"] = cash_pool(latest.get("money_cap"))
            row["total_liab"] = _to_float(latest.get("total_liab"))
            row["net_cash"] = net_cash_proxy(row["cash"], row["total_liab"])
        return row
    if bs is None or bs.empty:
        row["tier"] = "数据缺失"
        return row
    latest = bs.sort_values("end_date", ascending=False).iloc[0]
    row["bs_period"] = str(latest.get("end_date", ""))
    cash = cash_pool(latest.get("money_cap"))
    total_liab = _to_float(latest.get("total_liab"))
    row["cash"] = cash
    row["total_liab"] = total_liab
    row["t0"] = t0_nav(cash, total_liab, shares)
    t1_low, t1_high = t1_bounds(cash, total_liab, shares)
    # 双口径夹逼：t2 = 分项下界（无源项为 0）；t2_wide = 流动资产口径（v1.7
    # 分级表判定口径，存货未打折）。真实 T2 ∈ [t2, t2_wide]。
    row["t2"] = t2_nav(cash, latest.get("accounts_receiv"), None, None,
                       total_liab, shares)
    row["t2_wide"] = t2_nav_wide(latest.get("total_cur_assets"), total_liab, shares)
    status = tier_status(price, row["t0"], t1_low, t1_high, row["t2_wide"])
    row["tier"] = status["tier"]
    row["net_cash"] = net_cash_proxy(cash, total_liab)
    return row


def rank_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """T0 → T2 → 无资产垫等级 → 数据缺失；同等级内净现金代理降序。"""
    def key(r: Dict[str, Any]):
        order = _TIER_ORDER.get(r["tier"], 9 if r["tier"] == "数据缺失" else 5)
        net = r["net_cash"] if r["net_cash"] is not None else float("-inf")
        return (order, -net)
    return sorted(rows, key=key)


def render(rows: List[Dict[str, Any]], trade_date: str, pb_max: float,
           stage1_count: int) -> str:
    lines: List[str] = []
    ap = lines.append
    tier_counts: Dict[str, int] = {}
    for r in rows:
        tier_counts[r["tier"]] = tier_counts.get(r["tier"], 0) + 1

    ap(f"# 烟蒂初筛（A 股）：{trade_date}")
    ap("")
    ap(f"> Stage 1：PB ≤ {pb_max} 快筛，{stage1_count} 只入围；"
       f"Stage 2：逐股资产负债表判定资产垫。口径与单股指标包"
       f"（cigarbutt_metrics.md）完全一致。")
    ap("> 现金池为下界（无交易性金融资产/定期存款）；T2 为下界（无存货/其他流动"
       "资产）；T1 不可直接计算（无有息负债明细），T0 通过必蕴含 T1 通过。")
    ap(f"> 分级结果：{tier_counts}")
    ap("")
    ap("| 代码 | 名称 | 行业 | PB | 股价 | 现金池(亿) | 总负债(亿) | T0_NAV | "
       "T2下界 | T2流动 | 资产垫等级 | 净现金代理(亿) | 期次 |")
    ap("|:-----|:-----|:-----|---:|---:|---------:|---------:|------:|"
       "------:|------:|:---------|-------------:|:-----|")

    def yi(v: Optional[float]) -> str:
        return "—" if v is None else f"{v / 1e8:,.1f}"

    def nav(v: Optional[float]) -> str:
        return "—" if v is None else f"{v:.2f}"

    for r in rows:
        # ST 标记：名称本身常带 * 前缀（如 **ST），避免星号撞车
        st = "*" if r["st_flag"] and "ST" not in r["name"] else ""
        ap(f"| {r['ts_code']} | {st}{r['name']} | {r['industry']} | "
           f"{format_number(r['pb'], divider=1, decimals=2)} | "
           f"{format_number(r['price'], divider=1, decimals=2)} | "
           f"{yi(r['cash'])} | {yi(r['total_liab'])} | {nav(r['t0'])} | "
           f"{nav(r['t2'])} | {nav(r.get('t2_wide'))} | {r['tier']} | "
           f"{yi(r['net_cash'])} | {r['bs_period'] or '—'} |")
    ap("")
    ap("## 口径与边界")
    ap("")
    ap("- 初筛只做资产垫与破净，不做兑现逻辑/股息/Fact Check——入围 ≠ 可投资，")
    ap("  下一步是 `/cigarbutt-analysis {code}` 单股深度分析（Phase 1B/2/3 全流程）。")
    ap("- **负 PB（负净资产）会入围**：这正是深困境候选群；PB 对它们无意义，")
    ap("  单股分析按 v1.7 负净资产规则改用 市值/总资产 锚。")
    ap("- ST 股以名称前缀 `*` 标记，不在此剔除（A股特殊风险检查在单股阶段）。")
    ap("- 快照缓存与 screener 共用（`daily_basic_{trade_date}`）；但快照的 "
       "total_share 整列无源，")
    ap("  Stage 2 对每个入围者补一次单股 daily_basic 取股本（2 请求/只）。")
    ap("- 全部数值可由 data_pack §4 复算；现金池/T2 的下界性质见文件头。")
    return "\n".join(lines) + "\n"


def _latest_trade_date(client: Any) -> str:
    """最新已结算交易日。与 screener_core._get_latest_trade_date 同口径：
    19 点前用昨日（快照尚未结算）；快照本身是 latest 而非 as-of，该日期只做标注。"""
    from datetime import datetime, timedelta
    now = datetime.now()
    end = (now - timedelta(days=1)).strftime("%Y%m%d") if now.hour < 19 else now.strftime("%Y%m%d")
    start = (now - timedelta(days=10)).strftime("%Y%m%d")
    df = client._safe_call("trade_cal", exchange="SSE", start_date=start,
                           end_date=end, fields="cal_date,is_open")
    if df.empty:
        return end
    open_days = df[df["is_open"] == 1].sort_values("cal_date", ascending=False)
    return open_days.iloc[0]["cal_date"] if not open_days.empty else end


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="烟蒂初筛：PB 快筛 + 逐股 T0/T2 资产垫判定")
    parser.add_argument("--pb-max", type=float, default=DEFAULT_PB_MAX,
                        help=f"Stage 1 的 PB 上限（默认 {DEFAULT_PB_MAX}）")
    parser.add_argument("--limit", type=int, default=0,
                        help="Stage 2 最多评估多少只（0 = 不限，调试用）")
    parser.add_argument("--output", default="output/cigarbutt_screen.md",
                        help="输出路径（默认 output/cigarbutt_screen.md）")
    args = parser.parse_args(argv)

    from tushare_collector import TushareClient
    from cache_utils import ScreenerCache

    client = TushareClient()
    cache = ScreenerCache(os.path.join("output", ".screener_cache"))

    trade_date = _latest_trade_date(client)
    snapshot = cache.get(f"daily_basic_{trade_date}", SNAPSHOT_TTL_SECONDS)
    if snapshot is None:
        snapshot = client._cached_call(
            "daily_basic", trade_date=trade_date,
            fields="ts_code,trade_date,close,pb,total_share,circ_mv")
        if snapshot is not None and not snapshot.empty:
            cache.put(f"daily_basic_{trade_date}", snapshot)
    if snapshot is None or snapshot.empty:
        print(f"[cigarbutt_screen] 快照为空（trade_date={trade_date}），中止", file=sys.stderr)
        return 1

    candidates = stage1_filter(snapshot, args.pb_max)
    print(f"Stage 1: {len(candidates)} candidates (PB <= {args.pb_max})")

    if args.limit:
        candidates = candidates.head(args.limit)

    names = client._cached_basic_call(
        "stock_basic", ts_code="all", fields="ts_code,name,industry")
    name_map = {r["ts_code"]: (r.get("name", ""), r.get("industry", ""))
                for _, r in names.iterrows()} if not names.empty else {}

    rows: List[Dict[str, Any]] = []
    for i, (_, snap) in enumerate(candidates.iterrows(), 1):
        snap_d = snap.to_dict()
        name, industry = name_map.get(snap_d.get("ts_code"), ("", ""))
        snap_d["name"] = snap_d.get("name") or name
        snap_d["industry"] = industry
        try:
            quote = fetch_quote(client, snap_d["ts_code"])
            if quote is not None and not quote.empty:
                q = quote.sort_values("trade_date", ascending=False).iloc[0]
                for k in ("close", "pb", "total_share"):
                    if _to_float(snap_d.get(k)) is None:
                        snap_d[k] = q.get(k)
        except Exception as exc:
            print(f"[cigarbutt_screen] {snap_d.get('ts_code')}: quote {exc}", file=sys.stderr)
        try:
            bs = fetch_balance(client, snap_d["ts_code"])
        except Exception as exc:  # 单股失败不拖垮整轮——记数据缺失继续
            print(f"[cigarbutt_screen] {snap_d.get('ts_code')}: {exc}", file=sys.stderr)
            bs = None
        rows.append(build_row(snap_d, bs))
        if i % 20 == 0:
            print(f"  ...{i}/{len(candidates)}")

    rows = rank_rows(rows)
    text = render(rows, trade_date, args.pb_max, len(candidates))
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Output written to {args.output}")
    print(f"File size: {len(text.encode('utf-8')):,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
