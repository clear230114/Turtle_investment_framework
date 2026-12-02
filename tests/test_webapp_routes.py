"""Tests for scripts/webapp.py — routes over a temporary output/ tree."""

from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from webapp import create_app

DEEP_REPORT = """# 深度分析报告：宝丰能源（600989.SH）

> 分析日期：2026-09-08

**宝丰能源（600989.SH）— 观察。** 穿透回报率不足门槛。
"""

NOTES = """# 随手记

没有评级的关键词行，用于验证裸 MD 渲染。
"""


@pytest.fixture
def client(tmp_path):
    (tmp_path / "600989_宝丰能源_深度分析报告.md").write_text(DEEP_REPORT, encoding="utf-8")
    (tmp_path / "600989_宝丰能源_深度分析报告.html").write_text("<html>exported</html>", encoding="utf-8")
    (tmp_path / "notes.md").write_text(NOTES, encoding="utf-8")
    return TestClient(create_app(output_dir=tmp_path))


def test_index_lists_reports(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "报告库" in resp.text
    assert "宝丰能源" in resp.text
    assert "随手记" in resp.text


def test_report_with_export_redirects_to_html(client):
    # starlette TestClient 默认跟随重定向，显式关掉以验证 307；location 是 URL 编码的
    resp = client.get("/report/600989_宝丰能源_深度分析报告", follow_redirects=False)
    assert resp.status_code == 307
    assert unquote(resp.headers["location"]).endswith("/files/600989_宝丰能源_深度分析报告.html")


def test_report_with_export_redirect_followed(client):
    resp = client.get("/report/600989_宝丰能源_深度分析报告", follow_redirects=True)
    assert resp.status_code == 200
    assert "exported" in resp.text


def test_md_only_report_renders(client):
    resp = client.get("/report/notes")
    assert resp.status_code == 200
    assert "<h1>随手记</h1>" in resp.text


def test_report_missing_404(client):
    assert client.get("/report/does_not_exist").status_code == 404


def test_report_path_traversal_blocked(client):
    assert client.get("/report/..%2Foutside").status_code == 404


def test_files_serves_md_as_text(client):
    resp = client.get("/files/notes.md")
    assert resp.status_code == 200
    assert "随手记" in resp.text


def test_files_missing_404(client):
    assert client.get("/files/nope.md").status_code == 404


def test_files_traversal_blocked(client):
    assert client.get("/files/..%2Foutside.md").status_code == 404


def test_screener_page(client):
    resp = client.get("/screener")
    assert resp.status_code == 200
    assert "选股看板" in resp.text


def test_api_turtle_missing_404(client):
    assert client.get("/api/screener/turtle").status_code == 404


def test_api_turtle_ok(client, tmp_path):
    csv = (
        "ts_code,name,industry,channel,close,composite_score,floor_premium\n"
        "000543.SZ,皖能电力,电力,main,7.32,0.8,-0.08\n"
    )
    (tmp_path / "screener_results.csv").write_text(csv, encoding="utf-8")
    resp = client.get("/api/screener/turtle")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["rows"][0]["cells"]["name"]["s"] == "皖能电力"
    assert payload["rows"][0]["cells"]["floor_premium"]["s"] == "-0.1"


def test_api_cigarbutt_missing_404(client):
    assert client.get("/api/screener/cigarbutt").status_code == 404
