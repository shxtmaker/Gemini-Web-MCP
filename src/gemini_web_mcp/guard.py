"""数据安全拦截器（附件路径白名单与敏感文件阻断 + 8 类文本密钥/高熵扫描）。

安全设计原则：
1. 任何请求在进入限流器（`limiter`）与上游网络调用之前必须先经过 `ContentGuard.inspect_request()`；
   命中即抛出 `GeminiWebMCPError(ErrorCode.BLOCKED_BY_GUARD, ...)`，零配额消耗、零 8s 冷却等待。
2. 严禁在异常消息、`details` 或任何日志中回显命中的密钥明文或含 1PSID 的缓存文件名。
3. 附件校验同时覆盖原始路径与 `resolve()` 后的目标路径，拒绝目录、特殊设备及敏感文件名；
   文本附件扫描全文，二进制附件仅检查 PEM 私钥头与高置信度明文密钥前缀，避免误杀正常图片/PDF。
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
import stat
from collections import Counter
from pathlib import Path

from gemini_web_mcp.config import ErrorCode, GeminiWebMCPError, SecretRedactor

# 敏感文件名匹配模式（大小写不敏感）
SENSITIVE_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_*",
    "credentials*",
    "cookies.json",
    ".cached_cookies_*",
    ".npmrc",
    ".pypirc",
    ".netrc",
)

# 附件单次扫描最大字节数（10 MiB），防止超大二进制文件导致内存膨胀
_MAX_SCAN_BYTES = 10 * 1024 * 1024

# 1. 私钥块（PEM / OpenSSH / PGP 等）
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----")

# 2. AWS 凭据
_AWS_ACCESS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])")
_AWS_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])["']?(?:aws_secret_access_key|aws_session_token)["']?\s*[:=]\s*["']?([A-Za-z0-9/+=_\-]{20,})["']?"""
)

# 3. GCP / Google API Key 与 Service Account JSON
_GCP_API_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z\-_]{35}(?![A-Za-z0-9_-])")
_GCP_SA_TYPE_RE = re.compile(r"""["']type["']\s*:\s*["']service_account["']""")
_GCP_SA_PKEY_RE = re.compile(r"""["']private_key["']\s*:""")

# 4. GitHub Token
_GITHUB_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[0-9A-Za-z]{36,}|github_pat_[0-9A-Za-z_]{20,})(?![A-Za-z0-9_])"
)

# 5. 常见第三方 API Token（OpenAI / Anthropic / Slack / Stripe / HuggingFace）
_THIRD_PARTY_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Anthropic API Key",
        re.compile(r"(?<![A-Za-z0-9_-])sk-ant-(?:api\d{2}-)?[A-Za-z0-9\-_]{20,}"),
    ),
    (
        "OpenAI API Key",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:sk-(?:proj|svcacct|admin|live|test)-[A-Za-z0-9\-_]{16,}|sk-[A-Za-z0-9]{20,}(?![A-Za-z0-9_-])|sk-(?=[A-Za-z0-9\-_]*\d)[A-Za-z0-9\-_]{20,})"
        ),
    ),
    (
        "Slack Token",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z\-]{10,}"),
    ),
    (
        "Stripe Live Key",
        re.compile(r"(?<![A-Za-z0-9_])(?:sk|rk)_live_[0-9A-Za-z]{20,}"),
    ),
    (
        "HuggingFace Token",
        re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])"),
    ),
)

# 6. Google / Gemini Cookie 与 SNlM0e 凭据
_GOOGLE_COOKIE_CRED_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])["']?(?:__Secure-1PSID|__Secure-1PSIDTS|__Secure-1PSIDCC|__Secure-3PSID|__Secure-3PSIDTS|__Secure-OSID)["']?\s*[:=]\s*["']?[^\s,;'"<>]{4,}"""
)
_GOOGLE_COOKIE_JSON_OBJ_RE = re.compile(
    r"""(?i)["']name["']\s*:\s*["'](?:__Secure-1PSID|__Secure-1PSIDTS|__Secure-OSID)["'][^}\r\n]*["']value["']\s*:\s*["'][^"']{4,}["']"""
)
_SNLM0E_ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])["']?SNlM0e["']?\s*(?:[:=]\s*["']?[^\s,;'"<>]{6,}|,\s*["'][^\s"']{10,}["'])"""
)

# 7. 环境变量 / 配置文件式密钥赋值（含 >=16 位非占位符高熵值）
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])["']?(?:[A-Z0-9_]*_)?(?:API_?KEY|SECRET_?KEY|ACCESS_TOKEN|AUTH_TOKEN|REFRESH_TOKEN|PRIVATE_KEY|CLIENT_SECRET|DB_PASSWORD|DATABASE_PASSWORD|SIGNING_SECRET|ENCRYPTION_KEY|BEARER_TOKEN|APP_SECRET|MASTER_KEY|SECRET_TOKEN|JWT_SECRET)["']?\s*[:=]\s*["']?([^\s'"`,;}{)(\[\]<>]{16,})["']?"""
)
_BEARER_HEADER_RE = re.compile(
    r"""(?i)\bauthorization\s*:\s*bearer\s+([A-Za-z0-9\-._~+/=]{20,})"""
)

# 占位符识别（避免误杀教程/示例中的 YOUR_API_KEY 等模板值）
_PLACEHOLDER_SUBSTRINGS: tuple[str, ...] = (
    "your_",
    "your-",
    "placeholder",
    "changeme",
    "change_me",
    "change-me",
    "replace_me",
    "replace-me",
    "example_",
    "example-",
    "sample_",
    "insert_",
    "dummy_value",
    "<redacted>",
    "redacted",
)

# 8. 高熵独立字符串扫描及排除规则
_URL_MASK_RE = re.compile(r"""(?:https?|wss?|ftp|file)://[^\s<>'"`)\]]+""", re.IGNORECASE)
_WIN_PATH_MASK_RE = re.compile(r"""[A-Za-z]:\\[^\s'"`<>|]+""")
_CANDIDATE_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_\-.]{32,}")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PURE_HEX_RE = re.compile(r"^[0-9a-fA-F]{32,}$")
_SENSITIVE_KEY_CONTEXT_RE = re.compile(
    r"""(?i)(?:secret|token|key|password|passwd|pwd|credential|auth|bearer|apikey)\s*["']?\s*[:=]\s*["']?$"""
)
_PATH_EXTENSION_RE = re.compile(
    r"\.(?:py|pyi|md|txt|json|yaml|yml|toml|ini|cfg|conf|js|ts|tsx|jsx|go|rs|java|kt|c|cpp|h|hpp|cs|rb|php|sh|bash|zsh|ps1|bat|cmd|html|css|scss|xml|sql|csv|log|pdf|png|jpg|jpeg|gif|webp|svg|zip|tar|gz|lock|whl|exe|dll|so|dylib)$",
    re.IGNORECASE,
)
_DOTTED_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

# 二进制文件扫描用的高置信度明文字节正则（仅匹配明确结构前缀，避免误杀正常图片/PDF）
_BINARY_SECRET_PATTERNS: tuple[tuple[str, str, re.Pattern[bytes]], ...] = (
    (
        "private_key_block",
        "检测到 PEM/OpenSSH 私钥头",
        re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----"),
    ),
    (
        "aws_credentials",
        "检测到 AWS Access Key 前缀",
        re.compile(rb"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "gcp_credentials",
        "检测到 Google/GCP API Key 前缀",
        re.compile(rb"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z\-_]{35}(?![A-Za-z0-9_-])"),
    ),
    (
        "github_token",
        "检测到 GitHub Token 前缀",
        re.compile(
            rb"(?<![A-Za-z0-9_])(?:gh[pousr]_[0-9A-Za-z]{36,}|github_pat_[0-9A-Za-z_]{20,})(?![A-Za-z0-9_])"
        ),
    ),
    (
        "third_party_api_token",
        "检测到第三方 API Token 明文前缀",
        re.compile(
            rb"(?<![A-Za-z0-9_-])(?:sk-ant-(?:api\d{2}-)?[A-Za-z0-9\-_]{20,}|sk-(?:proj|svcacct|admin|live|test)-[A-Za-z0-9\-_]{16,}|xox[baprs]-[0-9A-Za-z\-]{10,}|(?:sk|rk)_live_[0-9A-Za-z]{20,}|hf_[A-Za-z0-9]{20,})"
        ),
    ),
    (
        "google_cookie_credential",
        "检测到 Google/Gemini Cookie 或 SNlM0e 凭据",
        re.compile(
            rb"(?i)(?:__Secure-1PSID|__Secure-1PSIDTS|__Secure-OSID|SNlM0e)\s*[:=]\s*[\"']?[^\s,;\"'<>]{6,}"
        ),
    ),
)


def shannon_entropy(text: str) -> float:
    """计算字符串的 Shannon 信息熵（单位：bits/char）。"""
    if not text:
        return 0.0
    length = len(text)
    counts = Counter(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_placeholder_value(value: str) -> bool:
    """判断环境变量赋值右侧值是否为常见非密钥占位符/引用/URL。"""
    stripped = value.strip()
    if not stripped:
        return True
    if stripped.startswith(("$", "<", "{", "%", "http://", "https://")):
        return True
    lower = stripped.lower()
    if any(marker in lower for marker in _PLACEHOLDER_SUBSTRINGS):
        return True
    if len(set(stripped)) <= 4:
        return True
    return False


def _is_high_entropy_secret_value(value: str, *, min_entropy: float = 3.3) -> bool:
    """判断敏感键名对应的赋值是否像真实密钥（排除占位符与低熵重复串）。"""
    if len(value) < 16 or _is_placeholder_value(value):
        return False
    # 紧邻敏感键名的长十六进制串（>=24 位）按密钥拦截
    if re.fullmatch(r"[0-9a-fA-F]{24,}", value):
        return shannon_entropy(value) >= 3.2

    has_lower = any("a" <= c <= "z" for c in value)
    has_upper = any("A" <= c <= "Z" for c in value)
    has_digit = any("0" <= c <= "9" for c in value)
    has_symbol = any(not c.isalnum() for c in value)
    if sum((has_lower, has_upper, has_digit, has_symbol)) < 2:
        return False
    return shannon_entropy(value) >= min_entropy


def _is_likely_filepath_token(token: str) -> bool:
    """判断候选高熵片段是否为常见文件路径，避免误杀路径字符串。"""
    if "\\" in token:
        return True
    if token.startswith(("/", "./", "../", "~/")):
        return True
    if "/" in token:
        if _PATH_EXTENSION_RE.search(token):
            return True
        segments = [seg for seg in token.split("/") if seg]
        # 多段纯小写/蛇形/连字符路径词（如 packages/core/src/components）视为路径而非 Base64 密钥
        if len(segments) >= 2 and all(re.fullmatch(r"[a-z0-9._-]+", seg) for seg in segments):
            return True
    return False


def _is_likely_dotted_namespace(token: str) -> bool:
    """排除 Java/Python/配置风格的多段点分标识符（保留 2 个点的 JWT 结构）。"""
    if token.count(".") < 3:
        return False
    parts = [p for p in token.split(".") if p]
    return len(parts) >= 4 and all(_DOTTED_SEGMENT_RE.fullmatch(p) for p in parts)


def _match_sensitive_filename(name: str) -> str | None:
    """若文件名命中敏感文件模式，返回命中的模式名，否则返回 None。"""
    lower = name.lower()
    for pattern in SENSITIVE_FILENAME_PATTERNS:
        if fnmatch.fnmatchcase(lower, pattern):
            return pattern
    return None


class ContentGuard:
    """发送前数据安全与附件白名单检查器。"""

    def __init__(
        self,
        redactor: SecretRedactor | None = None,
        *,
        high_entropy_threshold: float = 4.3,
        max_scan_bytes: int = _MAX_SCAN_BYTES,
    ) -> None:
        self._redactor = redactor if redactor is not None else SecretRedactor()
        self._high_entropy_threshold = high_entropy_threshold
        self._max_scan_bytes = max(1024, max_scan_bytes)

    def _safe_filename_label(self, path: Path) -> str:
        """返回脱敏后的安全文件基名，防止 `.cached_cookies_<1PSID>` 泄露到错误详情。"""
        name = path.name or str(path)
        if name.lower().startswith(".cached_cookies_"):
            return ".cached_cookies_<REDACTED>"
        return self._redactor.redact(name)

    def _raise_blocked(self, *, rule: str, source: str, reason: str) -> None:
        safe_source = self._redactor.redact(source)
        raise GeminiWebMCPError(
            ErrorCode.BLOCKED_BY_GUARD,
            (
                f"内容安全检查拦截（来源：{safe_source}，规则：{rule}）：{reason}。"
                "为防止凭据或敏感信息外泄已拒绝发送，请移除敏感内容后重试。"
            ),
            details={"rule": rule, "source": safe_source},
        )

    def scan_text(self, text: str, *, source: str = "prompt") -> None:
        """对输入文本执行全部 8 类敏感信息规则扫描；命中即抛出 BLOCKED_BY_GUARD（绝不回显明文）。"""
        if not text:
            return

        # 1. 私钥块
        if _PRIVATE_KEY_RE.search(text):
            self._raise_blocked(
                rule="private_key_block",
                source=source,
                reason="检测到私钥块头部（PRIVATE KEY）",
            )

        # 2. AWS 凭据
        if _AWS_ACCESS_KEY_RE.search(text):
            self._raise_blocked(
                rule="aws_credentials",
                source=source,
                reason="检测到 AWS Access Key ID",
            )
        for m in _AWS_SECRET_ASSIGN_RE.finditer(text):
            if not _is_placeholder_value(m.group(1)):
                self._raise_blocked(
                    rule="aws_credentials",
                    source=source,
                    reason="检测到 AWS Secret 赋值凭据",
                )

        # 3. GCP / Google API Key 与 Service Account JSON
        if _GCP_API_KEY_RE.search(text):
            self._raise_blocked(
                rule="gcp_credentials",
                source=source,
                reason="检测到 Google / GCP API Key",
            )
        if _GCP_SA_TYPE_RE.search(text) and _GCP_SA_PKEY_RE.search(text):
            self._raise_blocked(
                rule="gcp_credentials",
                source=source,
                reason="检测到 GCP Service Account JSON 凭据",
            )

        # 4. GitHub Token
        if _GITHUB_TOKEN_RE.search(text):
            self._raise_blocked(
                rule="github_token",
                source=source,
                reason="检测到 GitHub Token",
            )

        # 5. 常见第三方 API Token
        for label, pattern in _THIRD_PARTY_TOKEN_PATTERNS:
            if pattern.search(text):
                self._raise_blocked(
                    rule="third_party_api_token",
                    source=source,
                    reason=f"检测到疑似 {label}",
                )

        # 6. Google / Gemini Cookie 与 SNlM0e 凭据
        if (
            _GOOGLE_COOKIE_CRED_RE.search(text)
            or _GOOGLE_COOKIE_JSON_OBJ_RE.search(text)
            or _SNLM0E_ASSIGN_RE.search(text)
        ):
            self._raise_blocked(
                rule="google_cookie_credential",
                source=source,
                reason="检测到 Google / Gemini Cookie 或 SNlM0e 凭据",
            )

        # 7. 环境变量 / 配置式密钥赋值与 Bearer Token
        for m in _SECRET_ASSIGN_RE.finditer(text):
            if _is_high_entropy_secret_value(m.group(1)):
                self._raise_blocked(
                    rule="secret_assignment",
                    source=source,
                    reason="检测到高熵环境变量或配置密钥赋值",
                )
        for m in _BEARER_HEADER_RE.finditer(text):
            if _is_high_entropy_secret_value(m.group(1), min_entropy=3.5):
                self._raise_blocked(
                    rule="secret_assignment",
                    source=source,
                    reason="检测到 Authorization Bearer 凭据",
                )

        # 8. 独立高熵字符串检测（剔除 URL 与 Windows 路径后再逐 Token 精确过滤）
        masked = _URL_MASK_RE.sub(lambda m: " " * len(m.group(0)), text)
        masked = _WIN_PATH_MASK_RE.sub(lambda m: " " * len(m.group(0)), masked)

        for m in _CANDIDATE_TOKEN_RE.finditer(masked):
            raw_token = m.group(0)
            token = raw_token.strip(".-")
            if len(token) < 32:
                continue
            if _UUID_RE.fullmatch(token):
                continue
            if _is_likely_filepath_token(token) or _is_likely_dotted_namespace(token):
                continue

            if _PURE_HEX_RE.fullmatch(token):
                # 纯十六进制哈希默认放行，除非同行紧邻敏感键名
                line_start = masked.rfind("\n", 0, m.start()) + 1
                prefix = masked[max(line_start, m.start() - 48) : m.start()]
                if _SENSITIVE_KEY_CONTEXT_RE.search(prefix) and shannon_entropy(token) >= 3.2:
                    self._raise_blocked(
                        rule="secret_assignment",
                        source=source,
                        reason="检测到紧邻敏感键名的十六进制密钥",
                    )
                continue

            has_lower = any("a" <= c <= "z" for c in token)
            has_upper = any("A" <= c <= "Z" for c in token)
            has_digit = any("0" <= c <= "9" for c in token)
            has_symbol = any(c in "+/=_-" for c in token)
            class_count = sum((has_lower, has_upper, has_digit, has_symbol))

            # 要求混合字符类（至少 3 类且包含数字或 Base64 符号 +/=），避免误杀长英文驼峰标识符
            if class_count < 3 or not (has_digit or any(c in "+/=" for c in token)):
                continue

            if shannon_entropy(token) >= self._high_entropy_threshold:
                self._raise_blocked(
                    rule="high_entropy_secret",
                    source=source,
                    reason="检测到疑似高熵密钥或令牌字符串",
                )

    def _scan_binary_bytes(self, data: bytes, *, source: str) -> None:
        """对二进制附件做高置信度明文私钥头与厂商 Token 前缀扫描，不误杀正常图片/PDF。"""
        for rule_id, reason, pattern in _BINARY_SECRET_PATTERNS:
            if pattern.search(data):
                self._raise_blocked(rule=rule_id, source=source, reason=reason)
        if b'"type"' in data and b"service_account" in data and b'"private_key"' in data:
            self._raise_blocked(
                rule="gcp_credentials",
                source=source,
                reason="检测到嵌入的 GCP Service Account JSON 凭据",
            )

    def validate_and_scan_file(self, raw_path: str) -> Path:
        """校验单个用户显式附件路径（原路径 + resolve() 路径）并执行内容扫描。"""
        if not isinstance(raw_path, str) or not raw_path.strip():
            self._raise_blocked(
                rule="invalid_file_path",
                source="file:(empty)",
                reason="附件路径不能为空",
            )

        orig_path = Path(raw_path.strip()).expanduser()
        orig_label = self._safe_filename_label(orig_path)

        # 1. 先校验原始路径名是否命中敏感文件模式（防伪装或软链名本身敏感）
        if _match_sensitive_filename(orig_path.name) is not None:
            self._raise_blocked(
                rule="sensitive_filename",
                source=f"file:{orig_label}",
                reason="附件文件名命中敏感文件禁止规则",
            )

        # 2. 校验存在且为常规文件（拒绝目录、管道、套接字、特殊设备、坏符号链接）
        try:
            st_orig = os.stat(orig_path)
        except OSError:
            self._raise_blocked(
                rule="invalid_file_path",
                source=f"file:{orig_label}",
                reason="附件路径不存在或无法访问",
            )

        if not stat.S_ISREG(st_orig.st_mode):
            self._raise_blocked(
                rule="invalid_file_path",
                source=f"file:{orig_label}",
                reason="仅允许上传常规文件（已拒绝目录或特殊设备文件）",
            )

        # 3. 解析符号链接后的真实路径，再次校验敏感文件名与常规文件属性
        try:
            resolved_path = orig_path.resolve(strict=True)
            st_resolved = os.stat(resolved_path)
        except OSError:
            self._raise_blocked(
                rule="invalid_file_path",
                source=f"file:{orig_label}",
                reason="无法解析附件真实路径",
            )

        if not stat.S_ISREG(st_resolved.st_mode):
            self._raise_blocked(
                rule="invalid_file_path",
                source=f"file:{orig_label}",
                reason="符号链接目标不是常规文件",
            )

        resolved_label = self._safe_filename_label(resolved_path)
        if _match_sensitive_filename(resolved_path.name) is not None:
            self._raise_blocked(
                rule="sensitive_filename",
                source=f"file:{resolved_label}",
                reason="附件真实目标文件名命中敏感文件禁止规则",
            )

        # 4. 读取内容并区分文本 / 二进制执行对应扫描
        try:
            with resolved_path.open("rb") as fh:
                raw_bytes = fh.read(self._max_scan_bytes)
        except OSError:
            self._raise_blocked(
                rule="invalid_file_path",
                source=f"file:{resolved_label}",
                reason="无法读取附件内容",
            )

        file_source = f"file:{resolved_label}"
        if b"\x00" not in raw_bytes:
            try:
                decoded = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                self._scan_binary_bytes(raw_bytes, source=file_source)
            else:
                self.scan_text(decoded, source=file_source)
        else:
            self._scan_binary_bytes(raw_bytes, source=file_source)

        return resolved_path

    def inspect_request(
        self,
        text: str,
        files: list[str] | None = None,
        *,
        text_source: str = "prompt",
    ) -> list[Path]:
        """统一检查文本内容与显式附件列表，全部通过时返回已验证的 Path 列表。"""
        self.scan_text(text, source=text_source)
        validated: list[Path] = []
        if files:
            for item in files:
                validated.append(self.validate_and_scan_file(item))
        return validated
