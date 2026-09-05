"""HTTP client for the fuyao (同花顺金融数据) REST API.

Protocol (``Financial-API-main/docs/api/README.md``):

* Base URL ``https://fuyao.aicubes.cn``, every capability is a ``GET``.
* Auth header ``X-api-key``.
* Success is HTTP 200 **and** ``body["code"] == 0``.
* Envelope ``{code, message, request_id, data}``.

Throttle/backoff defaults mirror the official reference provider
(``python/marketdb/providers/rest.py``): ~5 QPS, 1.5s × attempt backoff with
±20% jitter, honouring ``Retry-After``.

The API key is never logged, never echoed, and never included in exception
messages.
"""

from __future__ import annotations

import hashlib
import os
import random
import time
from typing import Any, Dict, List, Optional

import requests

from .errors import (
    FuyaoApiError,
    FuyaoAuthError,
    MISSING_DATA_CODES,
    NON_RETRYABLE_CODES,
    RETRYABLE_CODES,
)

DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"

#: Unified credential env var mandated by ``Financial-API-main/AGENTS.md``.
API_KEY_ENV = "HITHINK_FINANCE_API_KEY"
#: Accepted aliases, checked in order after the unified name.
API_KEY_ENV_ALIASES = ("FUYAO_API_KEY", "API_KEY")


class _Sentinel:
    pass


MISSING = _Sentinel()

def resolve_api_key(explicit: Optional[str] = None) -> str:
    """Resolve the fuyao API key without ever echoing it.

    Order: explicit argument → ``HITHINK_FINANCE_API_KEY`` → aliases.
    ``config._load_env_file()`` is invoked first so a project-local ``.env``
    still works, matching the previous Tushare behaviour.

    Raises:
        FuyaoAuthError: if no key can be found. The message tells the user how
            to set one; it does not contain any partial key material.
    """
    if explicit:
        return explicit.strip()

    try:  # config lives one package up; tolerate being imported standalone
        from config import _load_env_file

        _load_env_file()
    except Exception:  # pragma: no cover - config is always importable in-repo
        pass

    for name in (API_KEY_ENV, *API_KEY_ENV_ALIASES):
        value = os.environ.get(name, "").strip()
        if value and value != "replace-me":
            return value

    raise FuyaoAuthError(
        2001,
        (
            f"{API_KEY_ENV} is not set.\n"
            f"  PowerShell (persistent): "
            f'[Environment]::SetEnvironmentVariable("{API_KEY_ENV}", "PASTE_KEY_HERE", "User")\n'
            f"  cmd (this session):      set {API_KEY_ENV}=PASTE_KEY_HERE\n"
            f"  or add {API_KEY_ENV}=PASTE_KEY_HERE to the project .env file\n"
            "  PASTE_KEY_HERE means the key itself — no angle brackets, no quotes.\n"
            "  A value left wrapped in placeholder brackets is transmitted verbatim and\n"
            "  refused with the same message as an invalid key, which is hard to diagnose.\n"
            "  Get a key at https://fuyao.aicubes.cn/admin"
        ),
    )


#: Project-root ``.env``, the same file ``config._load_env_file`` reads.
_ENV_FILE = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".env")
)


def key_fingerprint(value: str) -> str:
    """``sha256(key)[:8]`` — the only safe way to ask "is this the same key?".

    Two terminals, two machines, or a credential that works somewhere else and one
    the server rejects here can be compared without either value being displayed.
    Truncated to 8 hex characters: short enough to read aloud, wide enough that a
    collision between a handful of keys is not a practical concern.

    Whitespace is stripped first so the fingerprint matches what
    :func:`resolve_api_key` actually transmits.
    """
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()[:8]


def key_shape_problems(value: str) -> List[str]:
    """Defects in a *raw* key value that make the server reject it.

    Split out of :func:`_inspect_key` so an arbitrary value — one pasted at a
    prompt, say — is judged by exactly the same rules as the resolved one. Pass the
    raw string: surrounding whitespace is itself a finding, so it must not be
    pre-stripped.

    Returns Chinese, user-facing descriptions; empty list means "nothing locally
    wrong with this value", which is itself diagnostic (it moves the blame to the
    server or the network).
    """
    stripped = value.strip()
    if not stripped:
        return []

    problems = []
    if stripped != value:
        problems.append("首尾有空白（已自动去除，不影响发送）")
    if stripped[0] in "\"'" or stripped[-1] in "\"'":
        problems.append(
            "首尾有引号 \" 或 ' —— 环境变量不做去引号，引号会随 Key 一起发给服务端，"
            "必然被判为无效（.env 里的引号会被去掉，所以同一个 Key 放 .env 反而能用）"
        )
    # Wrapping punctuation that is not a quote — angle brackets above all. Setup
    # snippets write the placeholder as ``<your-key>``, so substituting the key and
    # leaving the brackets is the one way a wrong value passes every other check
    # here: it survives ``.strip()`` and carries no quote, no inner whitespace and no
    # non-ASCII. The server then answers exactly as it does for a key it has never
    # seen, so nothing downstream can separate the two. This cost a full three-way
    # control experiment on 2026-09-05 before a fingerprint comparison found it.
    pairs = {"<": ">", "`": "`", "(": ")", "[": "]", "{": "}",
             "«": "»", "（": "）", "【": "】", "《": "》"}
    lone = "".join(pairs) + "".join(pairs.values())
    if len(stripped) > 1 and pairs.get(stripped[0]) == stripped[-1]:
        problems.append(
            f"首尾被 {stripped[0]} {stripped[-1]} 包裹 —— 这对符号不属于 Key。"
            "安装说明里的占位符是「尖括号 + your-key」这种写法，替换时很容易把括号留下；"
            "环境变量不做去括号，它们会随 Key 一起发出去，而服务端对这种值的回答"
            "与「Key 无效」一字不差，所以只看报错永远查不出来"
        )
    elif stripped[0] in lone or stripped[-1] in lone:
        problems.append(
            f"首尾有 {stripped[0] if stripped[0] in lone else stripped[-1]}"
            " —— 括号/反引号不属于 Key，多半是从占位符或 Markdown 代码块里连带复制进来的"
        )
    if any(ch.isspace() for ch in stripped):
        problems.append("中间含空白/换行 —— 多半是多行粘贴或复制被截断")
    exotic = sorted({ch for ch in stripped if not 32 <= ord(ch) < 127})
    if exotic:
        problems.append(
            "含非 ASCII 字符 "
            + " ".join(f"U+{ord(c):04X}" for c in exotic[:6])
            + " —— 从网页复制常带全角引号/连字符，终端里与半角看不出区别"
        )
    if stripped == "replace-me":
        problems.append("值还是占位符 replace-me")
    return problems


def resolved_key_fingerprint(explicit: Optional[str] = None) -> Optional[str]:
    """Fingerprint of the key this process *would send*, or ``None`` if there is none.

    Routed through :func:`resolve_api_key` rather than re-reading the environment:
    the fingerprint has to describe the value that actually goes on the wire —
    same precedence, same stripping — or comparing it against another key proves
    nothing.
    """
    try:
        return key_fingerprint(resolve_api_key(explicit))
    except FuyaoAuthError:
        return None


def _inspect_key(explicit: Optional[str] = None):
    """Shared core of :func:`describe_key_source` / :func:`auth_failure_hint`.

    Returns ``(lines, problems, from_env, has_key)``: the safe report lines, the
    list of shape defects found, whether the winning value came from a real
    environment variable (as opposed to ``.env``), and whether a key was found
    at all. Never returns key material.
    """
    names = (API_KEY_ENV, *API_KEY_ENV_ALIASES)
    # Snapshot before ``.env`` is merged in: that is the only way to tell a real
    # environment variable apart from one ``.env`` supplied.
    from_real_env = {n for n in names if (os.environ.get(n) or "").strip()}

    try:
        from config import _load_env_file

        _load_env_file()
    except Exception:  # pragma: no cover - config is always importable in-repo
        pass

    def origin(name: str) -> str:
        return "环境变量" if name in from_real_env else ".env"

    lines = [f".env 文件: {'存在' if os.path.isfile(_ENV_FILE) else '不存在'}  {_ENV_FILE}"]

    present = [n for n in names if (os.environ.get(n) or "").strip()]
    lines.append("已设置: " + (", ".join(f"{n}[{origin(n)}]" for n in present) or "无"))
    if len(present) > 1:
        lines.append(
            f"  ⚠️ {len(present)} 个变量同时存在，只有 {present[0]} 生效，其余被忽略"
            f"（顺序 {' > '.join(names)}）——旧 Key 留在高优先级变量里就会一直发旧 Key"
        )

    from_env = False
    if explicit:
        value, source = explicit, "--api-key 命令行参数"
    else:
        value, source = "", "无（未找到可用 Key）"
        for name in present:
            raw = os.environ.get(name) or ""
            if raw.strip() != "replace-me":
                value, source = raw, f"{name}（{origin(name)}）"
                from_env = name in from_real_env
                break
    lines.append(f"生效来源: {source}")

    stripped = value.strip()
    if not stripped:
        lines.append("形态: 没有 Key 可检查")
        return lines, [], from_env, False

    lines.append(
        f"形态: 长度 {len(stripped)} 字符 · 指纹 sha256:{key_fingerprint(stripped)}"
    )

    problems = key_shape_problems(value)

    if problems:
        lines.append("发现问题:")
        lines.extend(f"  ✗ {p}" for p in problems)
    else:
        # State the finding, nothing more. This block is *shared*: ``--auth-probe``
        # prints it as its header, before a single request goes out, so it must not
        # assert that the server is rejecting anything. On the user's successful run
        # (2026-09-05) it did exactly that — 「是服务端在拒。跑 … --auth-probe 定性」
        # printed two lines above three ``code=0`` results, telling them to run the
        # command they were already running. The failure framing belongs to
        # ``auth_failure_hint``, which only ever runs after a real 2001/2003.
        lines.append(
            "形态检查: 无异常 → 本地拼装没问题，发出去的就是这个指纹对应的值"
        )
    return lines, problems, from_env, True


def describe_key_source(explicit: Optional[str] = None) -> str:
    """Report *where* the key came from and *what shape* it has — never its value.

    A ``code=2003`` means the server parsed our ``X-api-key`` header and refused
    the key, so the useful question is not "is a key set?" but "is the key that
    got sent the one I think I set?". Two defects account for most spurious
    2003s and neither is visible in the traceback:

    * **Literal quote characters.** ``config._load_env_file`` strips quotes from
      ``.env`` values (``value.strip().strip("'\\"")``) but an environment
      variable is only ``.strip()``-ed, so ``set KEY="abc"`` in cmd transmits
      ``"abc"`` with the quotes attached, while the same key in ``.env`` works.
    * **Non-ASCII look-alikes.** Copying a key out of a rendered page on a CJK
      system can pick up full-width or curly quotes that a terminal renders
      indistinguishably from the ASCII originals.

    Provenance matters too: ``_load_env_file`` honours
    ``if key not in os.environ``, so ``.env`` can never override a real
    environment variable — a stale key must be *removed*, not overwritten.

    Returns a multi-line, safe-to-paste block. The truncated SHA-256 fingerprint
    lets two terminals or machines be compared without displaying the key.
    """
    lines, _, _, _ = _inspect_key(explicit)
    return "\n".join(lines)


def auth_failure_hint(explicit: Optional[str] = None) -> str:
    """Key-safe, actionable guidance for a 2001/2003 rejection.

    Shared by both CLIs so a rejected key reads the same whichever entry point
    hit it. Contains no key material — only shape, provenance, and next steps.
    The steps are ordered by what the inspection actually found, so a clean key
    does not send the user hunting for stray quotes.
    """
    lines, problems, from_env, has_key = _inspect_key(explicit)

    steps = []
    if not has_key:
        steps.append(
            "本地一个 Key 都没找到（上面「已设置」为空），先配一个：cmd 里 "
            f"set {API_KEY_ENV}=你的Key（不要加引号），或 PowerShell 用 "
            f'[Environment]::SetEnvironmentVariable("{API_KEY_ENV}", "你的Key", "User") '
            "后新开终端，或把 "
            f"{API_KEY_ENV}=你的Key 写进项目根目录 .env（详见 docs/FUYAO_MIGRATION.md §9.3）。"
        )
    elif problems:
        steps.append(
            "本地拼装就已经错了，先修上面的形态问题。cmd 里写 "
            f"set {API_KEY_ENV}=你的Key（不要加引号）；PowerShell 用 "
            f'[Environment]::SetEnvironmentVariable("{API_KEY_ENV}", "你的Key", "User")，'
            "然后必须新开一个终端。"
        )
        steps.append(
            "改完重跑；若形态干净了还是 2003，才是账号侧问题——"
            "去 https://fuyao.aicubes.cn/admin 检查授权或重新签发"
            "（docs/api/README.md：2003 = 无权限或 Key 无效）。"
        )
    else:
        # Clean shape + rejection: the probe goes first because it decides whether the
        # console is even the right place to go. If 元信息 passes and A股 is refused,
        # the key is fine and the *subscription scope* is wrong — re-issuing the same
        # scope changes nothing. If the header never arrived, the console is irrelevant
        # and the proxy is the bug. Sending the user to re-issue a key first would in
        # both cases burn a key and leave the cause standing.
        steps.append(
            "形态干净，说明本地没拼错，要定性的是服务端为什么拒：跑 "
            "python scripts\\fuyao_selfcheck.py --auth-probe，"
            "它按域和按凭据各做一次对照实验，分出 Key 无效/已吊销、未开通该能力、"
            "请求头根本没送到（三种原因见 Financial-API-main/docs/mcp.md）。"
        )
        steps.append(
            "去 https://fuyao.aicubes.cn/admin 确认该 Key 未过期未吊销、"
            "且已开通 A 股接口权限，必要时重新签发"
            "（docs/api/README.md：2003 = 无权限或 Key 无效）。"
        )
        steps.append(
            "若你刚换过 Key：上面的指纹只取决于 Key 本身，"
            "在新开的终端里再跑一次，指纹变了才说明新 Key 真的读到了。"
        )
    if from_env:
        steps.append(
            "生效来源是环境变量，而 .env 不会覆盖已存在的环境变量——改 .env 不生效。"
            f'先删掉旧变量（PowerShell: [Environment]::SetEnvironmentVariable("{API_KEY_ENV}", $null, "User")）'
            "，再新开终端。"
        )
    steps.append("不要改用模拟数据绕过（Financial-API-main/docs/mcp/capability-map.md:58）。")

    return "\n".join(
        ["──── API Key 诊断（不显示 Key 本身）────"]
        + lines
        + ["──── 下一步 ────"]
        + [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    )


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class FuyaoClient:
    """Thin, retrying, self-throttling GET client over the fuyao REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_seconds: float = 1.5,
        min_interval_seconds: Optional[float] = None,
    ):
        self._api_key = resolve_api_key(api_key)
        self.base_url = (base_url or os.environ.get("FUYAO_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        # 0.2s ≈ 5 QPS, the safe default for the A-share REST quota.
        self.min_interval_seconds = (
            min_interval_seconds
            if min_interval_seconds is not None
            else _env_float("FUYAO_MIN_INTERVAL", 0.2)
        )
        self._last_request_at = 0.0
        self._session = requests.Session()
        self.request_count = 0

    # -- internals ---------------------------------------------------------

    def _throttle(self) -> None:
        gap = time.monotonic() - self._last_request_at
        if gap < self.min_interval_seconds:
            time.sleep(self.min_interval_seconds - gap)

    def _sleep_with_jitter(self, base: float, retry_after: Optional[float]) -> None:
        delay = retry_after if retry_after is not None else base
        jitter = delay * 0.2 * (2 * random.random() - 1)
        time.sleep(max(0.0, delay + jitter))

    @staticmethod
    def _retry_after(resp: Optional[requests.Response]) -> Optional[float]:
        if resp is None:
            return None
        raw = resp.headers.get("Retry-After")
        if not raw:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    # -- public API --------------------------------------------------------

    def get(self, path: str, params: Optional[Dict[str, Any]] = None,
            missing_ok: bool = True) -> Dict[str, Any]:
        """GET ``path`` and return the unwrapped ``data`` object.

        Args:
            path: Endpoint path beginning with ``/api/``.
            params: Query parameters; ``None`` values are dropped.
            missing_ok: When True, business codes that mean "no data for this
                query" (3001 unknown symbol, 3002 not ready, 3004 unsupported
                for this asset type, 4040 dump not ready) return ``{}`` instead
                of raising. Genuine failures still raise.

        Returns:
            The ``data`` member of the envelope, or ``{}`` when the payload is
            null/absent.
        """
        url = f"{self.base_url}{path}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {"X-api-key": self._api_key, "Accept": "application/json"}

        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            resp: Optional[requests.Response] = None
            try:
                resp = self._session.get(url, params=clean, headers=headers,
                                         timeout=self.timeout)
                self._last_request_at = time.monotonic()
                self.request_count += 1
                resp.raise_for_status()
                body = resp.json()
            except (requests.RequestException, ValueError) as exc:
                self._last_request_at = time.monotonic()
                if attempt == self.max_retries:
                    raise FuyaoApiError(
                        5002, f"transport failure after {attempt} attempts: {exc}",
                        path=path,
                    ) from exc
                self._sleep_with_jitter(
                    self.backoff_seconds * attempt,
                    self._retry_after(getattr(exc, "response", None)),
                )
                continue

            code = body.get("code", -1)
            if code == 0:
                return body.get("data") or {}

            message = body.get("message", "")
            request_id = body.get("request_id")

            if code in MISSING_DATA_CODES and missing_ok:
                return {}
            if code in RETRYABLE_CODES and attempt < self.max_retries:
                self._sleep_with_jitter(self.backoff_seconds * attempt,
                                        self._retry_after(resp))
                continue
            if code in (2001, 2002, 2003, 2004):
                raise FuyaoAuthError(code, message, request_id, path)
            if code in NON_RETRYABLE_CODES or attempt == self.max_retries:
                raise FuyaoApiError(code, message, request_id, path)

        raise FuyaoApiError(5002, "exhausted retries", path=path)



