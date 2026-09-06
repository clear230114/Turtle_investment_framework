"""Tests for scripts/config.py — API key, risk-free rate, stock codes, PDF utils."""

import pytest

from config import (DEFAULT_RISK_FREE_RATE, RISK_FREE_SANITY_BAND,
                    check_local_pdf, get_api_key, get_risk_free_meta,
                    get_risk_free_rate, validate_pdf, validate_stock_code)


# --- get_api_key() ---

class TestGetApiKey:
    def test_returns_key_when_set(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "abc123")
        assert get_api_key() == "abc123"

    def test_raises_when_not_set(self, monkeypatch):
        monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="HITHINK_FINANCE_API_KEY"):
            get_api_key()

    def test_raises_when_empty(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "")
        with pytest.raises(RuntimeError, match="HITHINK_FINANCE_API_KEY"):
            get_api_key()

    def test_placeholder_is_treated_as_unset(self, monkeypatch):
        """.env.sample ships ``replace-me``; copying it without editing must fail
        loudly rather than send a bogus key to the API."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "replace-me")
        with pytest.raises(RuntimeError, match="HITHINK_FINANCE_API_KEY"):
            get_api_key()

    @pytest.mark.parametrize("alias", ["FUYAO_API_KEY", "API_KEY"])
    def test_legacy_aliases_accepted(self, monkeypatch, alias):
        monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
        monkeypatch.setenv(alias, "via_alias")
        assert get_api_key() == "via_alias"

    def test_canonical_name_wins_over_alias(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "canonical")
        monkeypatch.setenv("FUYAO_API_KEY", "alias")
        assert get_api_key() == "canonical"

    def test_error_message_contains_no_key_material(self, monkeypatch):
        """The failure path must never echo a partial key."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "replace-me")
        with pytest.raises(RuntimeError) as exc:
            get_api_key()
        assert "replace-me" not in str(exc.value)

    def _write_env(self, monkeypatch, tmp_path, body):
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        (tmp_path / ".env").write_text(body, encoding="utf-8")
        import config as config_mod
        monkeypatch.setattr(config_mod, "__file__", str(scripts_dir / "config.py"))

    def test_loads_from_env_file(self, monkeypatch, tmp_path):
        """get_api_key() reads from .env when the env var is not set."""
        self._write_env(monkeypatch, tmp_path,
                        "HITHINK_FINANCE_API_KEY=from_env_file\n")
        monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
        assert get_api_key() == "from_env_file"

    def test_env_var_overrides_env_file(self, monkeypatch, tmp_path):
        """A real environment variable takes precedence over .env."""
        self._write_env(monkeypatch, tmp_path, "HITHINK_FINANCE_API_KEY=from_file\n")
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "from_env")
        assert get_api_key() == "from_env"

    def test_env_file_skips_comments(self, monkeypatch, tmp_path):
        """Comments and blank lines in .env are skipped."""
        self._write_env(
            monkeypatch, tmp_path,
            "# This is a comment\n\nHITHINK_FINANCE_API_KEY=valid_key\n")
        monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
        assert get_api_key() == "valid_key"

    def test_env_file_strips_quotes(self, monkeypatch, tmp_path):
        self._write_env(monkeypatch, tmp_path,
                        'HITHINK_FINANCE_API_KEY="quoted_key"\n')
        monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
        assert get_api_key() == "quoted_key"


# --- get_risk_free_rate() ---

class TestGetRiskFreeRate:
    """Rf has no endpoint in fuyao, so it is a configured constant.

    The ``configured`` flag is the point of the API: every consumer uses it to
    label the number as an assumption instead of presenting it as fetched data.
    """

    def test_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("FUYAO_RISK_FREE_RATE", raising=False)
        rate, configured = get_risk_free_rate()
        assert rate == DEFAULT_RISK_FREE_RATE
        assert configured is False

    def test_configured_value(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        assert get_risk_free_rate() == (1.85, True)

    def test_whitespace_only_is_unset(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "   ")
        assert get_risk_free_rate() == (DEFAULT_RISK_FREE_RATE, False)

    def test_malformed_falls_back_and_warns(self, monkeypatch, capsys):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85%")
        rate, configured = get_risk_free_rate()
        assert (rate, configured) == (DEFAULT_RISK_FREE_RATE, False)
        assert "FUYAO_RISK_FREE_RATE" in capsys.readouterr().err

    def test_value_is_percent_not_ratio(self, monkeypatch):
        """0.0185 would be a ratio; the contract is percent."""
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        rate, _ = get_risk_free_rate()
        assert 0.5 < rate < 20, "rate is expected in percent units"

    @pytest.mark.parametrize("raw", ["0.0185", "0.4", "6.1", "18.5", "-1"])
    def test_out_of_band_falls_back_and_warns(self, monkeypatch, capsys, raw):
        """A value outside RISK_FREE_SANITY_BAND is certainly wrong, so it is
        refused rather than propagated.

        ``0.0185`` (ratio typed where percent belongs) and ``18.5`` (decimal slip)
        are the two mistakes actually worth catching: neither raises anywhere
        downstream, they just tilt threshold II, WACC and the DDM together, and
        the report gives no sign of it. A labelled 2.0% assumption is recoverable;
        a plausible-looking wrong number is not.
        """
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", raw)
        rate, configured = get_risk_free_rate()
        assert (rate, configured) == (DEFAULT_RISK_FREE_RATE, False)
        assert "FUYAO_RISK_FREE_RATE" in capsys.readouterr().err

    @pytest.mark.parametrize("raw", ["0.5", "1.85", "6.0"])
    def test_band_edges_are_inclusive(self, monkeypatch, raw):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", raw)
        assert get_risk_free_rate() == (float(raw), True)

    def test_band_is_the_documented_one(self):
        """The coordinator's Step A0 validates against this exact band before
        writing .env, so drift between the two would let a rejected value in."""
        assert RISK_FREE_SANITY_BAND == (0.5, 6.0)


# --- get_risk_free_meta() ---

class TestGetRiskFreeMeta:
    """Provenance for the configured Rf: where it came from and as of when.

    §14 is the template for the project's 三件套 rule (source, date, raw value),
    so the interesting cases are the ones where provenance would be *wrong*
    rather than merely absent.
    """

    def test_both_unset_returns_none(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.delenv("FUYAO_RISK_FREE_SOURCE", raising=False)
        monkeypatch.delenv("FUYAO_RISK_FREE_ASOF", raising=False)
        assert get_risk_free_meta() == (None, None)

    def test_reads_both(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中国货币网")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "2026-09-04")
        assert get_risk_free_meta() == ("中国货币网", "2026-09-04")

    def test_compact_date_is_normalised(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "20260904")
        assert get_risk_free_meta()[1] == "2026-09-04"

    def test_ignored_when_rate_not_configured(self, monkeypatch):
        """The guard that matters: attributing the 2.0% default to 中债估值中心
        turns an assumption into a false citation, which survives review in a way
        an unlabelled assumption does not."""
        monkeypatch.delenv("FUYAO_RISK_FREE_RATE", raising=False)
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中债估值中心")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "2026-09-04")
        assert get_risk_free_meta() == (None, None)

    def test_ignored_when_rate_out_of_band(self, monkeypatch):
        """A rejected rate must not keep its provenance — the number in the
        report would then be 2.0% with someone else's citation attached."""
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "0.0185")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中债估值中心")
        assert get_risk_free_meta() == (None, None)

    @pytest.mark.parametrize("bad", ["2026/09/04", "Sep 4 2026", "2026-9-4", "今天"])
    def test_malformed_date_dropped_with_warning(self, monkeypatch, capsys, bad):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", bad)
        source, as_of = get_risk_free_meta()
        assert as_of is None
        assert "FUYAO_RISK_FREE_ASOF" in capsys.readouterr().err

    def test_whitespace_source_is_none(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "   ")
        assert get_risk_free_meta()[0] is None

    def test_source_without_date_is_allowed(self, monkeypatch):
        """A source with no date is weaker but not wrong; §14 renders it in the
        来源 column and simply omits the 数据日期 column."""
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中国货币网")
        monkeypatch.delenv("FUYAO_RISK_FREE_ASOF", raising=False)
        assert get_risk_free_meta() == ("中国货币网", None)


# --- validate_stock_code() ---

class TestValidateStockCode:
    # A-share with suffix
    def test_sh_code(self):
        assert validate_stock_code("600887.SH") == "600887.SH"

    def test_sz_code(self):
        assert validate_stock_code("000858.SZ") == "000858.SZ"

    def test_sz_gem_code(self):
        assert validate_stock_code("300750.SZ") == "300750.SZ"

    def test_star_market_code(self):
        assert validate_stock_code("688111.SH") == "688111.SH"

    # Plain digit codes
    def test_plain_sh(self):
        assert validate_stock_code("600887") == "600887.SH"

    def test_plain_sz(self):
        assert validate_stock_code("000858") == "000858.SZ"

    def test_plain_gem(self):
        assert validate_stock_code("300750") == "300750.SZ"

    def test_plain_star(self):
        assert validate_stock_code("688111") == "688111.SH"

    # Case insensitive
    def test_lowercase(self):
        assert validate_stock_code("600887.sh") == "600887.SH"

    # Suffix vs leading-digit cross-check（2026-09-05 加固：000910.SH 曾穿透校验
    # 导致全端点 Unknown thscode）
    def test_sz_code_with_sh_suffix_rejected(self):
        with pytest.raises(ValueError, match="000910"):
            validate_stock_code("000910.SH")

    def test_sh_code_with_sz_suffix_rejected(self):
        with pytest.raises(ValueError, match="600887"):
            validate_stock_code("600887.SZ")

    def test_gem_code_with_sh_suffix_rejected(self):
        with pytest.raises(ValueError, match="300750"):
            validate_stock_code("300750.SH")

    def test_star_code_with_sz_suffix_rejected(self):
        with pytest.raises(ValueError, match="688111"):
            validate_stock_code("688111.SZ")

    def test_bj_prefix_with_sh_suffix_rejected(self):
        with pytest.raises(ValueError, match="北交所"):
            validate_stock_code("830799.SH")

    def test_non_ashare_prefix_with_suffix_rejected(self):
        with pytest.raises(ValueError, match="900123"):
            validate_stock_code("900123.SH")

    # Whitespace
    def test_whitespace(self):
        assert validate_stock_code("  600887.SH  ") == "600887.SH"

    # Invalid codes
    def test_invalid_prefix(self):
        with pytest.raises(ValueError, match="Unrecognized"):
            validate_stock_code("900123")

    def test_invalid_format(self):
        with pytest.raises(ValueError, match="Unrecognized"):
            validate_stock_code("AAPL123")

    def test_empty(self):
        with pytest.raises(ValueError, match="Unrecognized"):
            validate_stock_code("")

    # --- Out-of-scope markets are rejected at the door ---
    # HK/US were dropped with Tushare. Rejecting here, rather than letting the
    # code through, is what keeps a nonsense report from being produced 13
    # sections later out of 13 empty frames.

    @pytest.mark.parametrize("code", ["00700.HK", "0700.HK", "9988.HK"])
    def test_hk_rejected(self, code):
        with pytest.raises(ValueError, match="A 股"):
            validate_stock_code(code)

    @pytest.mark.parametrize("code", ["AAPL.US", "aapl.us", "GOOGL.US"])
    def test_us_rejected(self, code):
        with pytest.raises(ValueError, match="A 股"):
            validate_stock_code(code)

    def test_bare_us_ticker_rejected(self):
        """``AAPL`` is no longer routed to .US; it is simply unrecognised."""
        with pytest.raises(ValueError, match="Unrecognized"):
            validate_stock_code("AAPL")

    def test_short_numeric_no_longer_means_hk(self):
        """``700`` used to become 00700.HK. It must now fail, not silently
        resolve to a market the pipeline cannot serve."""
        with pytest.raises(ValueError, match="Unrecognized"):
            validate_stock_code("700")

    # --- 北交所 opt-in ---

    def test_bj_rejected_by_default(self, monkeypatch):
        monkeypatch.delenv("FUYAO_ENABLE_BJ", raising=False)
        with pytest.raises(ValueError, match="北交所"):
            validate_stock_code("830799.BJ")

    def test_bj_allowed_when_enabled(self, monkeypatch):
        monkeypatch.setenv("FUYAO_ENABLE_BJ", "1")
        assert validate_stock_code("830799.BJ") == "830799.BJ"

    @pytest.mark.parametrize("prefix", ["4", "8"])
    def test_bare_bj_prefix_explains_itself(self, monkeypatch, prefix):
        """A bare 8xxxxx must not be silently routed to SZ."""
        monkeypatch.delenv("FUYAO_ENABLE_BJ", raising=False)
        with pytest.raises(ValueError, match="北交所"):
            validate_stock_code(f"{prefix}30799")


# --- check_local_pdf() ---

class TestCheckLocalPdf:
    def test_finds_matching_pdf(self, tmp_path):
        pdf = tmp_path / "600887_2023_annual.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2023, str(tmp_path))
        assert result is not None
        assert "600887" in result

    def test_finds_chinese_pattern(self, tmp_path):
        pdf = tmp_path / "伊利600887_2023年报.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887", 2023, str(tmp_path))
        assert result is not None

    def test_returns_none_when_no_match(self, tmp_path):
        result = check_local_pdf("600887.SH", 2023, str(tmp_path))
        assert result is None

    def test_returns_none_wrong_year(self, tmp_path):
        pdf = tmp_path / "600887_2022_annual.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2023, str(tmp_path))
        assert result is None

    def test_strips_suffix(self, tmp_path):
        pdf = tmp_path / "600887_2023_report.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2023, str(tmp_path))
        assert result is not None

    def test_finds_interim_report(self, tmp_path):
        """check_local_pdf finds interim report when report_type='中报'."""
        pdf = tmp_path / "600887_2025_中报.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2025, str(tmp_path), report_type="中报")
        assert result is not None
        assert "中报" in result

    def test_interim_does_not_match_annual(self, tmp_path):
        """check_local_pdf with report_type='中报' does not match annual reports."""
        pdf = tmp_path / "600887_2025_年报.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2025, str(tmp_path), report_type="中报")
        assert result is None

    def test_finds_interim_h1_pattern(self, tmp_path):
        """check_local_pdf finds H1-named interim reports."""
        pdf = tmp_path / "600887_2025_H1.pdf"
        pdf.write_text("fake", encoding="utf-8")
        result = check_local_pdf("600887.SH", 2025, str(tmp_path), report_type="中报")
        assert result is not None


# --- validate_pdf() ---

class TestValidatePdf:
    def test_valid_pdf(self, tmp_path):
        pdf = tmp_path / "report.pdf"
        # Write PDF magic bytes + enough content to exceed 100KB
        with open(pdf, "wb") as f:
            f.write(b"%PDF-1.4 ")
            f.write(b"\x00" * (101 * 1024))
        is_valid, reason = validate_pdf(str(pdf))
        assert is_valid is True
        assert "Valid" in reason

    def test_file_not_found(self):
        is_valid, reason = validate_pdf("/nonexistent/file.pdf")
        assert is_valid is False
        assert "not found" in reason

    def test_file_too_small(self, tmp_path):
        pdf = tmp_path / "tiny.pdf"
        pdf.write_bytes(b"%PDF-1.4 tiny content")
        is_valid, reason = validate_pdf(str(pdf))
        assert is_valid is False
        assert "too small" in reason.lower()

    def test_wrong_magic_bytes(self, tmp_path):
        pdf = tmp_path / "fake.pdf"
        with open(pdf, "wb") as f:
            f.write(b"NOT A PDF FILE")
            f.write(b"\x00" * (101 * 1024))
        is_valid, reason = validate_pdf(str(pdf))
        assert is_valid is False
        assert "magic" in reason.lower() or "%PDF" in reason
