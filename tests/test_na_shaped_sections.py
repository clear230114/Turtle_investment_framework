"""Render every section from a *fuyao-shaped* frame: rows present, unsupported
columns ``pd.NA``.

This file exists because of a gap, not a feature. The fixtures under
``tests/fixtures/mock_tushare_responses/`` are complete **Tushare** frames, so
``fuyao.convert.ensure_columns`` never has anything to fill and no renderer in the
suite ever met a ``pd.NA``. Post-migration that is not what production looks like:
fuyao omits fields Tushare supplied, ``ensure_columns`` fills them with ``pd.NA``,
and the rows are otherwise real. An entire defect class lived in that gap and
surfaced only on the user's machine:

* ``bool(pd.NA)`` raises ``TypeError: boolean value of NA is ambiguous``, so the
  pre-migration missing-value idioms — ``if value:``, ``v is not None and v == v``
  — became hard failures. Note ``float('nan')`` is *truthy* and ``None`` is falsy,
  so none of the three missing markers behave alike.
* ``str(pd.NA)`` is ``"<NA>"``, which renders into a table cell as literal text and
  — because ``"<"`` (0x3C) sorts above every digit (0x39) — poisons ``max()`` over
  a set of ``YYYYMMDD`` strings.

**Why the assertions read the rendered text rather than just calling the code:**
``assemble_data_pack`` wraps each section in ``except Exception`` and appends
「数据获取失败: {e}」 to the document. A section that raises therefore produces a
*successful* return value, so "it did not raise" proves nothing at all. The failure
markers in the output are the only observable.

The frames here are deliberately more hostile than reality — every non-identity
column is NA for every endpoint at once — because the cost of one over-strict test
is a false red, while the cost of a fixture that is too kind is exactly what
happened: 1000 green tests and a broken deploy.
"""

import re
import tempfile

import pandas as pd
import pytest

from fuyao import mapping
from fuyao.convert import ensure_columns
from tests.support import make_client
from tushare_modules.financials import _extreme_at

CODE = "600887.SH"

#: Five annual periods, newest first — the order every ``.iloc[0]`` ("latest
#: period") and every ``_cagr`` call in ``financials.py`` assumes.
ANNUAL = ["20241231", "20231231", "20221231", "20211231", "20201231"]

#: Enough sessions for the rolling windows in §2/§11 to have something to chew on.
SESSIONS = ["20250115", "20250114", "20250113", "20250110", "20250109"]

#: Weekly bars spanning >1 year so the 10-year-low baseline path is entered.
WEEKS = ["20250110", "20241227", "20240705", "20230707", "20160914"]


def na_frame(endpoint: str, rows: list) -> pd.DataFrame:
    """A frame with this endpoint's full column contract, only ``rows`` supplied.

    Built through the production ``ensure_columns`` rather than by writing
    ``pd.NA`` literals, so the fill marker can never drift out of sync with what
    the provider actually produces.
    """
    base = pd.DataFrame(rows) if rows else pd.DataFrame()
    return ensure_columns(base, mapping.EXPECTED_COLUMNS[endpoint])


def na_responses() -> dict:
    """One NA-shaped frame per endpoint the collector reaches for."""
    return {
        # ``name`` deliberately left NA: ``bool(name)`` on the basic-info row was
        # one of the live raise sites.
        "stock_basic": na_frame("stock_basic", [{"ts_code": CODE}]),
        "daily_basic": na_frame("daily_basic",
                                [{"ts_code": CODE, "trade_date": d} for d in SESSIONS]),
        "daily": na_frame("daily",
                          [{"ts_code": CODE, "trade_date": d} for d in SESSIONS]),
        "weekly": na_frame("weekly",
                           [{"ts_code": CODE, "trade_date": d} for d in WEEKS]),
        "income": na_frame("income",
                           [{"ts_code": CODE, "end_date": d} for d in ANNUAL]),
        "balancesheet": na_frame("balancesheet",
                                 [{"ts_code": CODE, "end_date": d} for d in ANNUAL]),
        "cashflow": na_frame("cashflow",
                             [{"ts_code": CODE, "end_date": d} for d in ANNUAL]),
        "fina_indicator": na_frame("fina_indicator",
                                   [{"ts_code": CODE, "end_date": d} for d in ANNUAL]),
        # ``div_proc`` must stay NA rather than 「实施」: the renderer filters on it,
        # and a filter fed pd.NA is a different code path from one fed a string.
        "dividend": na_frame("dividend",
                             [{"ts_code": CODE, "end_date": d} for d in ANNUAL]),
        "fina_mainbz": na_frame("fina_mainbz",
                                [{"ts_code": CODE, "end_date": ANNUAL[0]}]),
        "top10_holders": na_frame("top10_holders",
                                  [{"ts_code": CODE, "end_date": ANNUAL[0]}]),
        "fina_audit": na_frame("fina_audit",
                               [{"ts_code": CODE, "end_date": ANNUAL[0]}]),
        "pledge_stat": na_frame("pledge_stat",
                                [{"ts_code": CODE, "end_date": ANNUAL[0]}]),
        "repurchase": na_frame("repurchase",
                               [{"ts_code": CODE, "end_date": ANNUAL[0]}]),
        "yc_cb": na_frame("yc_cb",
                          [{"ts_code": CODE, "trade_date": SESSIONS[0]}]),
    }


#: Sections ``assemble_data_pack`` builds, with the exact header text it emits.
#: Kept as a literal list so that a section silently disappearing from the
#: assembler is a red test rather than a shorter document.
SECTIONS = [
    "1. 基本信息", "2. 市场行情", "3. 合并利润表", "3P. 母公司利润表",
    "4. 合并资产负债表", "4P. 母公司资产负债表", "5. 现金流量表", "6. 分红历史",
    "7. 股东与治理", "9. 主营业务构成", "11. 十年周线行情", "12. 关键财务指标",
    "13. 风险警示", "14. 无风险利率", "15. 股票回购", "16. 股权质押", "17. 衍生指标",
]

#: Every way a swallowed exception announces itself in the document.
FAILURE_MARKERS = ["数据获取失败", "计算失败", "Traceback", "TypeError", "KeyError"]


@pytest.fixture(scope="module")
def na_pack():
    """The full data pack rendered from NA-shaped frames, built once.

    ``_cache_dir`` is redirected to a scratch directory because the financial
    endpoints go through the TTL disk cache, which would otherwise read the repo's
    real ``output/`` cache and quietly make these frames not-NA. ``tempfile``
    rather than the ``tmp_path_factory`` fixture, matching ``_make_client`` in
    ``test_tushare_client.py``.
    """
    client = make_client(na_responses())
    client._cache_dir = tempfile.mkdtemp(prefix="na_shaped_cache_")
    client._cache_enabled = False
    return client.assemble_data_pack(CODE)


class TestNaShapedDataPack:
    """The whole document survives frames whose values are all ``pd.NA``."""

    @pytest.mark.parametrize("marker", FAILURE_MARKERS)
    def test_no_section_swallowed_an_exception(self, na_pack, marker):
        """Parametrized per marker so the failure message names the cause.

        On a red, grep the output for the marker: the assembler prints the section
        header immediately before its own error line, so the preceding ``##`` is the
        section that raised.
        """
        assert marker not in na_pack, (
            f"「{marker}」 in the rendered pack — a section raised and "
            f"assemble_data_pack swallowed it into the document"
        )

    @pytest.mark.parametrize("section", SECTIONS)
    def test_every_section_is_still_rendered(self, na_pack, section):
        assert section in na_pack, f"section vanished from the pack: {section}"

    def test_na_never_reaches_the_page(self, na_pack):
        """``"<NA>"`` in a cell is a formatting bug, not missing data.

        Missing renders as 「-」/「—」. ``"<NA>"`` means a raw ``pd.NA`` went through
        ``str()`` or an f-string instead of the ``format_*`` helpers, and beyond
        looking wrong it sorts above every digit, so one in a date column silently
        changes which row is 「最新」.
        """
        assert "<NA>" not in na_pack

    def test_nan_never_reaches_the_page(self, na_pack):
        """Same rule for the float spelling of missing."""
        leaked = re.findall(r"(?<![\w.])nan(?![\w.])", na_pack, flags=re.IGNORECASE)
        assert not leaked, f"{len(leaked)} bare 'nan' token(s) rendered"

    def test_the_pack_is_not_a_stub(self, na_pack):
        """Guards the guard: if the fixture somehow produced nothing, the two
        「never reaches the page」 assertions above would pass vacuously."""
        assert len(na_pack) > 2000, f"pack suspiciously small: {len(na_pack)} chars"

    def test_provenance_and_units_survive(self, na_pack):
        assert "同花顺金融数据 (fuyao)" in na_pack
        assert "百万元" in na_pack


class TestNaShapedFramesAreActuallyNa:
    """Guards the fixture itself. If ``ensure_columns`` ever stopped filling with
    ``pd.NA`` — switching to ``None`` or ``NaN`` — every test above would keep
    passing while no longer testing the thing it was written for."""

    def test_unsupplied_columns_are_pd_na(self):
        df = na_responses()["income"]
        assert df["revenue"].isna().all()
        assert df["revenue"].iloc[0] is pd.NA

    def test_supplied_columns_survive(self):
        df = na_responses()["income"]
        assert list(df["end_date"]) == ANNUAL

    def test_frames_are_not_empty(self):
        """``.empty`` must be False, otherwise every renderer takes its 「暂无数据」
        short-circuit and formats nothing — which is the case the old fixtures
        already covered."""
        for name, df in na_responses().items():
            assert not df.empty, f"{name} is empty; renderer would short-circuit"

    def test_column_contract_is_complete(self):
        for name, df in na_responses().items():
            missing = set(mapping.EXPECTED_COLUMNS[name]) - set(df.columns)
            assert not missing, f"{name} missing {sorted(missing)}"


class TestExtremeAt:
    """``_extreme_at`` — the 52-week / 10-year high-and-low lookup.

    Split out from the whole-pack test because this one helper is where §2 and §11
    both died, and because the failure it prevents is *runtime-dependent*: on
    pandas 2 the old code produced ``KeyError: nan``, on pandas 3 ``idxmax`` raises
    ``ValueError`` before that. A test that names the helper survives either.
    """

    def _prices(self, highs):
        return pd.DataFrame({"trade_date": SESSIONS[:len(highs)], "high": highs})

    def test_finds_the_extreme_and_its_date(self):
        df = self._prices([10.0, 25.5, 12.0, 8.0, 9.0])
        value, date = _extreme_at(df, "high", "trade_date", mode="max")
        assert value == 25.5
        assert date == SESSIONS[1]

    def test_min_mode(self):
        df = self._prices([10.0, 25.5, 12.0, 8.0, 9.0])
        value, date = _extreme_at(df, "high", "trade_date", mode="min")
        assert value == 8.0
        assert date == SESSIONS[3]

    def test_all_na_column_yields_no_extreme_instead_of_raising(self):
        df = self._prices([pd.NA] * 5)
        assert _extreme_at(df, "high", "trade_date", mode="max") == (None, None)

    def test_partially_na_column_uses_the_rows_it_has(self):
        """Missing rows are skipped, not treated as zero — a gap in the price
        series must not become the 10-year low."""
        df = self._prices([pd.NA, 25.5, pd.NA, 8.0, pd.NA])
        assert _extreme_at(df, "high", "trade_date", mode="min") == (8.0, SESSIONS[3])

    def test_absent_column_yields_no_extreme(self):
        df = pd.DataFrame({"trade_date": SESSIONS})
        assert _extreme_at(df, "high", "trade_date", mode="max") == (None, None)

    def test_object_dtype_is_compared_numerically(self):
        """The NA-filled frames arrive as ``object`` dtype, where an unconverted
        ``.idxmax()`` would compare lexically and call 9 larger than 25."""
        df = self._prices(pd.Series(["9.0", "25.5"], dtype=object))
        value, _ = _extreme_at(df, "high", "trade_date", mode="max")
        assert value == 25.5
