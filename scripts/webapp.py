"""Local read-only web console for the Turtle Investment Framework.

三个页面：
  /            报告库——output/ 下所有分析报告与数据包的索引、筛选、阅读入口
  /report/{id} 阅读页——MD 渲染（有同名导出 HTML 时直接跳转该 HTML）
  /screener    选股看板——龟龟选股器 CSV + 烟蒂初筛 MD 的交互表格与分布图

启动：
  .venv\\Scripts\\python scripts/webapp.py                # http://127.0.0.1:8000
  .venv\\Scripts\\python scripts/webapp.py --port 8080

output/ 严格只读；LLM 分析阶段仍在 Claude Code 中运行，本工具只负责「看」。
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from report_to_html import _FALLBACK_CSS, md_to_html
from webapp_modules import scanner, screeners

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEBAPP_DIR = PROJECT_ROOT / "webapp"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

MEDIA_TYPES = {
    ".html": "text/html",
    ".md": "text/plain; charset=utf-8",
    ".pdf": "application/pdf",
    ".json": "application/json",
    ".csv": "text/csv; charset=utf-8",
}


def create_app(output_dir: Path | None = None) -> FastAPI:
    output_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
    output_dir = output_dir.resolve()
    templates = Jinja2Templates(directory=str(WEBAPP_DIR / "templates"))
    app = FastAPI(title="龟龟投资框架 · 本地工作台", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(WEBAPP_DIR / "static")), name="static")

    def _safe_rel(rel: str) -> str | None:
        """规范化相对路径；含 .. 或越界时返回 None。"""
        rel = (rel or "").strip().strip("/")
        if not rel or ".." in rel.split("/") or "\\" in rel:
            return None
        full = (output_dir / rel).resolve()
        if not full.is_relative_to(output_dir):
            return None
        return rel

    @app.get("/")
    async def index(request: Request):
        entries = scanner.scan_reports(output_dir)
        type_counts = Counter(e.strategy for e in entries)
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "nav": "reports",
                "entries": entries,
                "stock_count": len({e.code for e in entries if e.code}),
                "type_counts": sorted(type_counts.items(), key=lambda kv: -kv[1]),
                "latest_date": entries[0].date if entries else None,
            },
        )

    @app.get("/screener")
    async def screener_page(request: Request):
        return templates.TemplateResponse(request, "screener.html", {"nav": "screener"})

    @app.get("/api/screener/turtle")
    async def api_turtle():
        csv_path = output_dir / "screener_results.csv"
        if not csv_path.is_file():
            raise HTTPException(status_code=404, detail="screener_results.csv not found")
        return screeners.load_turtle_screener(csv_path)

    @app.get("/api/screener/cigarbutt")
    async def api_cigarbutt():
        md_path = output_dir / "cigarbutt_screen.md"
        if not md_path.is_file():
            raise HTTPException(status_code=404, detail="cigarbutt_screen.md not found")
        return screeners.parse_cigarbutt_screen(md_path)

    @app.get("/report/{report_id:path}")
    async def report_view(request: Request, report_id: str):
        rel = _safe_rel(report_id)
        if rel is None:
            raise HTTPException(status_code=404)

        md_path = output_dir / f"{rel}.md"
        html_path = output_dir / f"{rel}.html"
        # 已有导出 HTML（报告仪表盘）时直接跳转，与设计一致
        if html_path.is_file():
            return RedirectResponse(url=f"/files/{rel}.html", status_code=307)
        if not md_path.is_file():
            raise HTTPException(status_code=404)

        text = md_path.read_text(encoding="utf-8", errors="replace")
        entries = scanner.scan_reports(output_dir)
        entry = next((e for e in entries if e.id == rel), None)
        siblings = (
            [e for e in entries if e.code and entry and e.code == entry.code and e.id != rel]
            if entry and entry.code
            else []
        )
        return templates.TemplateResponse(
            request,
            "report.html",
            {
                "title": entry.title if entry else md_path.stem,
                "body": md_to_html(text),
                "report_css": _FALLBACK_CSS,
                "md_rel": f"{rel}.md",
                "siblings": siblings,
                "sibling_code": entry.code if entry else "",
            },
        )

    @app.get("/files/{file_path:path}")
    async def files(file_path: str):
        rel = _safe_rel(file_path)
        if rel is None:
            raise HTTPException(status_code=404)
        full = output_dir / rel
        if not full.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(full, media_type=MEDIA_TYPES.get(full.suffix.lower(), "application/octet-stream"))

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="龟龟投资框架本地工作台（只读）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--output-dir", default=None, help="覆盖 output/ 目录位置（默认项目根下 output/）")
    args = parser.parse_args()

    import uvicorn

    application = create_app(output_dir=Path(args.output_dir)) if args.output_dir else app
    print(f"龟龟投资框架本地工作台 → http://{args.host}:{args.port}")
    uvicorn.run(application, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
