"""Shared test fixtures for Turtle Investment Framework."""

import json
import os
import sys

import pytest

# Add scripts/ to path so we can import from there
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
#: Mock payloads shaped like the *Tushare column contract* the fuyao adapters
#: reproduce — not like raw fuyao responses. The directory name is a holdover.
MOCK_TUSHARE_DIR = os.path.join(FIXTURES_DIR, "mock_tushare_responses")


@pytest.fixture
def fixtures_dir():
    """Path to the test fixtures directory."""
    return FIXTURES_DIR


@pytest.fixture
def mock_tushare_dir():
    """Path to the mock API response directory (Tushare-shaped frames)."""
    return MOCK_TUSHARE_DIR


@pytest.fixture
def load_mock_response():
    """Factory fixture to load a mock API response by filename."""

    def _load(filename: str) -> dict:
        filepath = os.path.join(MOCK_TUSHARE_DIR, filename)
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)

    return _load


@pytest.fixture
def sample_stock_code():
    """Standard test stock code (Yili 伊利股份)."""
    return "600887.SH"


# --- Provider doubles ---------------------------------------------------------
# The doubles themselves live in tests/support.py so module-level helpers can
# import them; these fixtures exist for tests that would rather be handed one.


@pytest.fixture
def fake_provider():
    """The FakeProvider class, e.g. ``fake_provider({"income": df})``."""
    from tests.support import FakeProvider
    return FakeProvider


@pytest.fixture
def client_factory():
    """``make_client([responses])`` — a TushareClient on a provider double."""
    from tests.support import make_client
    return make_client


@pytest.fixture
def tmp_output_dir(tmp_path):
    """Temporary output directory for test file generation."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    return output_dir


# Mark integration tests that require the live fuyao API
integration = pytest.mark.skipif(
    not os.environ.get("HITHINK_FINANCE_API_KEY"),
    reason="HITHINK_FINANCE_API_KEY not set, skipping integration test",
)


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "integration: mark test as requiring live API access")


@pytest.fixture(autouse=True)
def _isolate_env_file(monkeypatch, tmp_path):
    """Keep tests off the real .env and off any inherited fuyao env vars.

    Without this, a developer with ``FUYAO_RISK_FREE_RATE`` exported would see
    different Rf-dependent assertions than CI does, ``HITHINK_FINANCE_API_KEY``
    being present would let a mistakenly-unmocked call reach the network, and a
    non-zero ``FUYAO_RATE_DELAY`` would make every collector test sleep.
    """
    import config as config_mod

    monkeypatch.setattr(config_mod, "__file__", str(tmp_path / "scripts" / "config.py"))
    names = ("HITHINK_FINANCE_API_KEY", "FUYAO_API_KEY", "API_KEY",
             "FUYAO_RISK_FREE_RATE", "FUYAO_RISK_FREE_SOURCE",
             "FUYAO_RISK_FREE_ASOF", "FUYAO_PRICE_ADJUST", "FUYAO_ENABLE_BJ",
             "FUYAO_BASE_URL", "FUYAO_MIN_INTERVAL", "FUYAO_SNAPSHOT_PAGE",
             "FUYAO_INDICATOR_PERIODS", "FUYAO_RATE_DELAY", "TUSHARE_RATE_DELAY")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    yield
    # config._load_env_file() assigns straight into os.environ, which bypasses
    # monkeypatch's undo log. Scrub again on the way out so a test that exercised
    # .env loading cannot leak a key into the next test.
    for name in names:
        os.environ.pop(name, None)
