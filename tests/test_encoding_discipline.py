"""编码纪律回归：遍历第一方 .py 的 locale 敏感文件 API，断言全部显式声明 encoding。

背景（docs/PROJECT_STATUS.md §3.1①）：cp936 locale 下裸 open() 的危险不在响面
（UnicodeDecodeError 一眼可见），在静默面——UTF-8 的中文字节经常同时是合法的 GBK
序列，文件不报错地解码成乱码（"实施"→"瀹炴柦"），过滤器随之静默丢弃每一行。
这类缺陷在 Linux/UTF-8 上永远不可见，本测试拦的是新代码引入的第 15 处。

覆盖范围（接受 encoding 参数、受平台 locale 影响的 API）：
- 内建 ``open()`` 与 ``io.open()``：mode 为文本（或缺省）时必须显式 encoding；
- ``Path.read_text()`` / ``Path.write_text()``：默认同样走 locale，必须显式。

范围外（有意排除）：
- ``pdfplumber.open`` / ``fitz.open`` 等二进制格式的库函数——没有 encoding 参数；
- ``Financial-API-main/``——第三方 API 参考资料，非本仓库维护的代码；
- 二进制模式（mode 含 'b'）——encoding 不适用。
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

EXCLUDED_DIRS = {
    "__pycache__",
    ".venv",
    ".git",
    ".pytest_cache",
    "Financial-API-main",
    "output",
    "tushare_data",
}

# (ast.Call 判定名 -> 是否必须带 encoding) 的两类入口
BUILTIN_TEXT_OPENS = {"open"}
PATH_TEXT_METHODS = {"read_text", "write_text"}


def _iter_python_files():
    for path in sorted(REPO_ROOT.rglob("*.py")):
        if EXCLUDED_DIRS.intersection(path.relative_to(REPO_ROOT).parts):
            continue
        yield path


def _classify_call(node):
    """把 ast.Call 归类为 ('builtin', 'open') / ('path', 方法名)，不可判定返回 None。"""
    if isinstance(node.func, ast.Name):
        if node.func.id in BUILTIN_TEXT_OPENS:
            return ("builtin", node.func.id)
        return None
    if isinstance(node.func, ast.Attribute):
        recv = node.func.value
        if node.func.attr == "open" and isinstance(recv, ast.Name) and recv.id == "io":
            return ("builtin", "open")
        if node.func.attr in PATH_TEXT_METHODS:
            return ("path", node.func.attr)
    return None


def _mode_is_binary(call):
    mode = None
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        mode = call.args[1].value
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            mode = kw.value.value
    # mode 动态拼接（非常量）时按文本从严处理：宁可要求显式 encoding
    return mode is not None and "b" in mode


def _has_encoding(call):
    return any(kw.arg == "encoding" for kw in call.keywords)


def test_every_locale_sensitive_file_api_declares_encoding():
    violations = []
    checked = 0
    for path in _iter_python_files():
        tree = ast.parse(path.read_bytes().decode("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            info = _classify_call(node)
            if info is None:
                continue
            kind, name = info
            checked += 1
            if kind == "path":
                if not _has_encoding(node):
                    where = path.relative_to(REPO_ROOT)
                    violations.append(f"{where}:{node.lineno} {name}() 缺 encoding")
            elif name == "open" and not _mode_is_binary(node) and not _has_encoding(node):
                where = path.relative_to(REPO_ROOT)
                violations.append(f"{where}:{node.lineno} open() 文本模式缺 encoding")

    # 底线：当前代码库约 60+ 个调用点。扫描覆盖数骤降说明遍历本身失效
    #（比如仓库根定位错了），必须先炸在这里，不能静默通过。
    assert checked >= 40, f"只覆盖到 {checked} 个调用点，文件遍历可能失效"
    assert not violations, (
        "以下 locale 敏感调用缺显式 encoding。cp936 下 UTF-8 中文会被静默误读成乱码"
        "（不报错，过滤器静默丢行），修复方式：加 encoding=\"utf-8\"。"
        "见 docs/PROJECT_STATUS.md §3.1①：\n" + "\n".join(violations)
    )
