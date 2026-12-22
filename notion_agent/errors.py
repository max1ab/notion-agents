from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

YES = "yes"
NO = "no"
UNKNOWN = "unknown"

STAGE_PRELAUNCH = "prelaunch"
STAGE_STARTUP = "startup"
STAGE_RESUME = "resume"
STAGE_EXECUTION = "execution"
STAGE_RESULT = "result"
STAGE_UNKNOWN = "unknown"

AUTO_RETRYABLE_CODES = frozenset({"rate_limited", "network_error"})
_PROGRESS_MESSAGE = "notion_progress"

# Sanitization patterns (defense-in-depth; user-facing text also uses controlled templates).
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_AUTH_RE = re.compile(r"(?i)(authorization[\"']?\s*:\s*[\"']?(?:basic|bearer)\s+|bearer\s+)[^\s,;'\"]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:[a-z0-9]+_)*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|notion[_-]?token|secret|password|passwd|token|cookie)[\"']?)"
    r"(\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"
)
_PREFIX_TOKEN_RE = re.compile(
    r"\b(?:sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|ntn_[A-Za-z0-9_-]{8,}|"
    r"secret_[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9_-]{8,}|"
    r"AIza[A-Za-z0-9_-]{12,})\b"
)
_UNIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:~|/(?:Users|home|nfs|private|var|tmp|opt|etc|root|Volumes|Applications|Library|System|usr))"
    r"/[^\s'\"`)\],;：。]+"
)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s'\"`)\],;：。]+")
_MCP_SERVER_RE = re.compile(r"in\s+`mcp_servers\.([A-Za-z0-9_-]{1,64})`")

# Structured error code mapping (primary classification path).
_STRUCTURED_CODE_MAP = {
    "permanently_locked": "session_locked",
    "permanentlylocked": "session_locked",
    "session_permanently_locked": "session_locked",
    "thread_permanently_locked": "session_locked",
    "conversation_permanently_locked": "session_locked",
    "cyberpolicy": "policy_blocked",
    "cyber_policy": "policy_blocked",
    "cyber_policy_violation": "policy_blocked",
    "policy_violation": "policy_blocked",
    "content_policy_violation": "policy_blocked",
    "safety_policy": "policy_blocked",
    "permission_denied": "permission_denied",
    "permission_error": "permission_denied",
    "permission_denials": "permission_denied",
    "sandbox_denied": "permission_denied",
    "sandbox_error": "permission_denied",
    "sandboxerror": "permission_denied",
    "approval_declined": "permission_denied",
    "model_not_found": "model_unavailable",
    "modelnotfound": "model_unavailable",
    "model_unavailable": "model_unavailable",
    "invalid_model": "model_unavailable",
    "unsupported_model": "model_unavailable",
    "session/set_model": "model_unavailable",
    "unauthorized": "auth_failed",
    "authentication_failed": "auth_failed",
    "authentication_error": "auth_failed",
    "invalid_api_key": "auth_failed",
    "billing_error": "auth_failed",
    "insufficient_quota": "auth_failed",
    "401": "auth_failed",
    "rate_limit": "rate_limited",
    "rate_limited": "rate_limited",
    "rate_limit_error": "rate_limited",
    "rate_limit_exceeded": "rate_limited",
    "rate_limit_event": "rate_limited",
    "overloaded_error": "rate_limited",
    "resource_exhausted": "rate_limited",
    "usage_limit_exceeded": "rate_limited",
    "usagelimitexceeded": "rate_limited",
    "429": "rate_limited",
    "529": "rate_limited",
    "httpconnectionfailed": "network_error",
    "http_connection_failed": "network_error",
    "network_error": "network_error",
    "connection_error": "network_error",
    "econnreset": "network_error",
    "etimedout": "network_error",
    "502": "network_error",
    "503": "network_error",
    "504": "network_error",
    "session_not_found": "session_resume_failed",
    "thread_not_found": "session_resume_failed",
    "conversation_not_found": "session_resume_failed",
}

_STRUCTURED_PRIORITY = (
    "session_locked",
    "policy_blocked",
    "permission_denied",
    "model_unavailable",
    "auth_failed",
    "rate_limited",
    "network_error",
    "session_resume_failed",
)

# Explicit permanent lock / busy checks (disambiguate permanent lock from cyberPolicy and active writer).
_SESSION_BUSY_RE = re.compile(r"already\s+has\s+an\s+active\s+writer|原会话正在被其他进程占用", re.I)
_SESSION_LOCKED_RE = re.compile(
    r"\b(?:session|thread|conversation)(?:\s+(?:is|was|has been))?[\s_]*permanently[\s_]*locked\b"
    r"|(?:会话|对话|线程)(?:已被|已|被)?永久锁定",
    re.I,
)

# Ordered text fallback rules (used only when no structured error code matched).
_TEXT_FALLBACK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "policy_blocked",
        re.compile(
            r"\bcyber[_ -]?policy(?:[_ -]?violation)?\b"
            r"|\b(?:content|safety|usage)[_ -]?policy(?:[_ -]?violation)?\b"
            r"|\bpolicy[_ -]?violation\b"
            r"|(?:blocked|refused)\s+by\s+(?:safety\s+|content\s+|usage\s+|cyber\s+)?policy"
            r"|violates?\s+(?:our\s+)?(?:safety\s+|content\s+|usage\s+|cyber\s+)?policy"
            r"|\bguardrail(?:s)?\b|策略拦截|合规策略|安全策略",
            re.I,
        ),
    ),
    (
        "permission_denied",
        re.compile(
            r"\bpermission_denied\b|\bpermission_error\b|\bsandbox_?denied\b|\bsandbox_?error\b"
            r"|permission\s+check\s+failed|permission\s+denied|user\s+denied\s+permission"
            r"|headless\s+mode\s+cannot\s+prompt\s+for|auto-denied|approval\s+declined"
            r"|权限被拒绝|权限拒绝|operation\s+not\s+permitted",
            re.I,
        ),
    ),
    (
        "model_unavailable",
        re.compile(
            r"\bmodel[_ -]?(?:not[_ -]?found|unavailable|invalid|unsupported)\b"
            r"|\b(?:invalid|unknown|unsupported|unavailable)\s+model\b"
            r"|\bno\s+model\s+selected\b"
            r"|(?:the\s+)?model\b[^.\n]{0,80}\b(?:not\s+found|does\s+not\s+exist|unavailable|"
            r"not\s+available|not\s+supported|unsupported|deprecated|invalid|disabled|do\s+not\s+have\s+access)"
            r"|not_found_error[^.\n]{0,60}\bmodel\b|session/set_model\s*:"
            r"|模型不可用|模型不存在|不支持该模型|无权访问该模型",
            re.I,
        ),
    ),
    (
        "config_error",
        re.compile(
            r"invalid\s+transport|unrecognized\s+option|unexpected\s+argument|unknown\s+(?:option|flag)"
            r"|error\s+loading\s+config|failed\s+to\s+load\s+bootstrap\s+configuration|config\.toml|strict-config"
            r"|disable_memory_args|Codex\s+App\s+Server\s+不支持配置参数|Codex\s+参数.*缺少值|pi\s+不支持配置参数",
            re.I,
        ),
    ),
    (
        "auth_failed",
        re.compile(
            r"not\s+logged\s+in|login\s+required|\bunauthorized\b|\b(?:http|status(?:_code)?)\s*[:=]?\s*401\b"
            r"|authentication[_ ]?(?:failed|error)|(?:invalid|missing)[_ ]?api[_ ]?key|no\s+api\s+key\s+found"
            r"|(?:expired|invalid)\s+token|token\s+expired|billing[_ ]?error|credit\s+balance\s+is\s+too\s+low"
            r"|insufficient[_ ]?quota|account\s+suspended|鉴权失败|登录态",
            re.I,
        ),
    ),
    (
        "rate_limited",
        re.compile(
            r"\b(?:http|status(?:_code)?)\s*[:=]?\s*(?:429|529)\b"
            r"|\brate[_ -]?limit(?:ed|_exceeded)?\b|too\s+many\s+requests|requests\s+per\s+minute"
            r"|\boverloaded[_ -]?error\b|temporarily\s+overloaded|\bretry[-_ ]?after\b"
            r"|\bresource_exhausted\b|\busage[_ ]?limit[_ ]?exceeded\b|限流|请求过于频繁",
            re.I,
        ),
    ),
    (
        "network_error",
        re.compile(
            r"connection\s+(?:reset|refused|closed|failed|aborted|timed\s+out|dropped|lost)"
            r"|\beconnreset\b|\beconnrefused\b|\betimedout\b|\benotfound\b|\bepipe\b|broken\s+pipe|socket\s+hang\s+up"
            r"|\bnetwork[_ -]?error\b|fetch\s+failed|\bhttp[_ ]?connection[_ ]?failed\b|dns\s+(?:lookup|resolution)"
            r"|tls\s+handshake|ssl\s+error|\b(?:http|status(?:_code)?)\s*[:=]?\s*(?:502|503|504)\b"
            r"|bad\s+gateway|service\s+unavailable|gateway\s+timeout|stream\s+disconnected|upstream\s+(?:disconnect|timeout)"
            r"|transport\s+closed|网络中断|网络连接失败|连接超时|连接中断",
            re.I,
        ),
    ),
    (
        "session_resume_failed",
        re.compile(
            r"(?:CLI|Codex|Claude\s+Code|pi)\s+未确认恢复指定(?:的)?原?会话|agy\s+未确认指定会话|pi\s+会话无法恢复"
            r"|会话\s*ID\s*(?:不一致|在执行期间发生变化)|会话文件路径(?:不一致|在执行期间发生变化)|会话无法恢复"
            r"|(?:session|thread|conversation)\s+not\s+found|no\s+conversation\s+found\s+with\s+session\s+id"
            r"|(?:failed\s+to|cannot|unable\s+to)\s+resume\s+(?:session|thread|conversation)"
            r"|thread/resume\s*:|session/resume\s*:",
            re.I,
        ),
    ),
)

_PROTOCOL_FRAMING_RE = re.compile(
    r"Agent\s+流在确认轮次结束前关闭|agy\s+未返回有效的最终结果|agy\s+未确认成功"
    r"|ACP\s+未返回有效的最终回答|未在流关闭后退出|轮次\s*ID\s*不一致"
    r"|pi\s+未确认轮次结束|pi\s+执行被中止|pi\s+未返回最终助理消息|pi\s+输出因长度上限被截断"
    r"|pi\s+响应未正常完成|pi\s+响应未完成|pi\s+将主提示词当作命令消费|pi\s+缺少已确认的会话\s*ID"
    r"|pi\s+缺少已确认的会话文件路径|pi\s+未返回有效的会话文件路径|pi\s+在结束前会话复核阶段提前关闭连接"
    r"|pi\s+结束前会话复核失败|pi\s+未返回主\s*prompt\s*命令的确认回执|pi\s+主提示词返回了非预期的处置状态"
    r"|pi\s+结束时仍有未消费的排队指令|pi\s+运行中补充指令未确认消费完成"
    r"|\berror_max_turns\b|\berror_max_budget_usd\b",
    re.I,
)
_GENERIC_PROTOCOL_TOKEN_RE = re.compile(
    r"(?:failed|error|turn\.failed|turn\s+failed|error_during_execution|cancelled|interrupted|missing_status)",
    re.I,
)


def sanitize_text(text: str) -> str:
    """Redact credentials, tokens, proxy passwords, and local absolute paths."""
    if not text:
        return ""
    cleaned = _URL_CREDS_RE.sub(r"\1[redacted]@", str(text))
    cleaned = _AUTH_RE.sub(r"\1[redacted]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2[redacted]", cleaned)
    cleaned = _PREFIX_TOKEN_RE.sub("[redacted]", cleaned)
    cleaned = _UNIX_PATH_RE.sub("[本地路径已脱敏]", cleaned)
    cleaned = _WIN_PATH_RE.sub("[本地路径已脱敏]", cleaned)
    return cleaned


def has_progress_output(text: str) -> bool:
    """Return True if text contains at least one valid notion_progress JSON line."""
    if not text:
        return False
    for line in str(text).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(payload, dict) or payload.get("type") != _PROGRESS_MESSAGE:
            continue
        percent = payload.get("percent")
        minutes = payload.get("remaining_minutes")
        stage = payload.get("stage")
        if (
            type(percent) is int
            and 0 <= percent < 100
            and (minutes is None or (type(minutes) is int and 0 < minutes <= 1440))
            and isinstance(stage, str)
            and stage.strip()
        ):
            return True
    return False


def read_local_stderr(run: dict, *, max_bytes: int = 32768) -> str:
    run_dir = run.get("run_dir")
    if not run_dir:
        return ""
    path = Path(run_dir) / "stderr.log"
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as stream:
            return stream.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


@dataclass(frozen=True)
class RunFailure:
    source: str
    stage: str
    code: str
    message: str
    summary_reason: str
    retryable: str
    can_resume: str
    session_locked: bool = False
    next_step: str = ""
    startup_failed: bool = False
    exit_code: int | None = None
    auto_retry_attempts: int = 0
    auto_retry_exhausted: bool = False
    auto_retry_skipped_reason: str = ""

    def to_dict(self) -> dict:
        data = {
            "source": self.source,
            "stage": self.stage,
            "code": self.code,
            "message": self.message,
            "summary_reason": self.summary_reason,
            "retryable": self.retryable,
            "can_resume": self.can_resume,
            "session_locked": self.session_locked,
            "next_step": self.next_step,
            "startup_failed": self.startup_failed,
        }
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if self.auto_retry_attempts:
            data["auto_retry_attempts"] = self.auto_retry_attempts
        if self.auto_retry_exhausted:
            data["auto_retry_exhausted"] = True
        if self.auto_retry_skipped_reason:
            data["auto_retry_skipped_reason"] = self.auto_retry_skipped_reason
        return data

    @classmethod
    def from_dict(cls, data: dict) -> RunFailure:
        return cls(
            source=str(data.get("source") or UNKNOWN),
            stage=str(data.get("stage") or STAGE_UNKNOWN),
            code=str(data.get("code") or "unknown_error"),
            message=str(data.get("message") or "执行失败，原因未知"),
            summary_reason=str(data.get("summary_reason") or data.get("message") or "执行失败"),
            retryable=str(data.get("retryable") or UNKNOWN),
            can_resume=str(data.get("can_resume") or UNKNOWN),
            session_locked=bool(data.get("session_locked", False)),
            next_step=str(data.get("next_step") or ""),
            startup_failed=bool(data.get("startup_failed", False)),
            exit_code=data.get("exit_code"),
            auto_retry_attempts=int(data.get("auto_retry_attempts") or 0),
            auto_retry_exhausted=bool(data.get("auto_retry_exhausted", False)),
            auto_retry_skipped_reason=str(data.get("auto_retry_skipped_reason") or ""),
        )


def _extract_structured_codes(events) -> set[str]:
    """Collect normalized error code tokens from structured runner error events."""
    found: set[str] = set()

    def visit(item):
        if isinstance(item, dict):
            for key in ("codexErrorInfo", "code", "type", "subtype", "method", "httpStatusCode", "status_code", "status"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    found.add(val.strip().lower())
                elif isinstance(val, int) and not isinstance(val, bool):
                    found.add(str(val))
            err = item.get("error")
            if isinstance(err, str) and err.strip() and " " not in err.strip():
                found.add(err.strip().lower())
            elif isinstance(err, (dict, list)):
                visit(err)
            if isinstance(item.get("data"), (dict, list)):
                visit(item["data"])
        elif isinstance(item, list):
            for sub in item:
                visit(sub)

    visit(events or ())
    return found


def _flatten_error_events(events) -> list[str]:
    parts: list[str] = []

    def visit(item):
        if isinstance(item, str):
            if item.strip():
                parts.append(item.strip())
        elif isinstance(item, dict):
            for key in ("codexErrorInfo", "code", "type", "subtype", "method", "status", "message", "error", "errors", "data"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    parts.append(f"{key}={val}")
                elif isinstance(val, (dict, list)):
                    visit(val)
        elif isinstance(item, list):
            for sub in item:
                visit(sub)

    visit(events or ())
    return parts


def _agent_mention_hint(agent: str) -> str:
    from .executors import mention_hint
    return mention_hint(agent)


def _detect_stage(run: dict, code: str, *, startup_failed: bool) -> str:
    if run.get("prelaunch_failure"):
        return STAGE_PRELAUNCH
    if code in ("session_busy", "session_resume_failed") and run.get("resume_session_id"):
        return STAGE_RESUME
    if startup_failed:
        return STAGE_STARTUP
    if code == "progress_only" or (code == "protocol_error" and run.get("exit_code") == 0):
        return STAGE_RESULT
    if run.get("session_id") or run.get("phase") == "running" or run.get("exit_code") is not None:
        return STAGE_EXECUTION
    return STAGE_UNKNOWN


def _default_can_resume(run: dict, code: str, *, startup_failed: bool) -> str:
    if code == "session_locked":
        return NO
    if code in ("policy_blocked", "session_resume_failed", "unknown_error", "timeout", "interrupted", "protocol_error"):
        if startup_failed and not run.get("resume_session_id"):
            return NO
        if code == "unknown_error":
            return UNKNOWN
        return UNKNOWN if (run.get("session_id") or run.get("resume_session_id")) else NO
    if code == "session_busy":
        return YES
    if run.get("prelaunch_failure") or startup_failed:
        return YES if run.get("resume_session_id") else NO
    if run.get("session_id") or run.get("resume_session_id"):
        return YES
    return NO if run.get("exit_code") is not None else UNKNOWN


def _classify_prelaunch(run: dict) -> RunFailure:
    step = sanitize_text(str(run.get("prelaunch_failure") or "启动前准备"))
    raw_error = str(run.get("error") or "")
    agent = run.get("agent") or UNKNOWN
    mention = _agent_mention_hint(agent)
    can_resume = YES if run.get("resume_session_id") else NO

    if problem := run.get("workspace_problem"):
        code, msg = "launch_failed", sanitize_text(str(problem))
        next_step = f"核对工作区后用 {mention} 重试。"
    elif "disable_memory_args" in raw_error and ("配置无效" in raw_error or "不支持自定义" in raw_error):
        code, msg = "config_error", "disable_memory_args 配置无效，请检查 config.toml"
        next_step = f"修正本机 config.toml 后用 {mention} 重试。"
    elif "Codex App Server 不支持配置参数" in raw_error or ("Codex 参数" in raw_error and "缺少值" in raw_error):
        code, msg = "config_error", "Codex 启动参数配置无效，请检查 config.toml 的 args 与 disable_memory_args"
        next_step = f"修正本机 config.toml 后用 {mention} 重试。"
    elif "pi 不支持配置参数" in raw_error:
        code, msg = "config_error", "pi 启动参数配置无效，请检查 config.toml 的 args 与 disable_memory_args"
        next_step = f"修正本机 config.toml 后用 {mention} 重试。"
    elif "会话无法恢复" in raw_error or "会话文件缺失" in raw_error:
        code, msg = "session_resume_failed", "会话无法恢复或原会话文件缺失。"
        next_step = f"请核对原会话状态后用 {mention} 重试或另建任务卡。"
        return RunFailure(
            source=agent if agent != UNKNOWN else "runner",
            stage=STAGE_RESUME,
            code=code,
            message=msg,
            summary_reason=msg,
            retryable=NO,
            can_resume=NO,
            session_locked=False,
            next_step=next_step,
            startup_failed=True,
            exit_code=run.get("exit_code"),
        )
    elif "服务曾中断" in raw_error or "服务停止" in raw_error:
        code, msg = "interrupted", "服务中断，未自动重跑"
        next_step = f"确认服务恢复后用 {mention} 重试。"
    elif "派单条件变化" in raw_error:
        code, msg = "launch_failed", "启动前派单条件已变化，未启动 Agent"
        next_step = f"核对状态或路由后用 {mention} 重试。"
    else:
        code, msg = "launch_failed", f"{step}失败"
        next_step = f"修正「{step}」环节后，新增评论用 {mention} 重试。"

    return RunFailure(
        source="runner" if "启动 Agent CLI" in step else "worker",
        stage=STAGE_PRELAUNCH,
        code=code,
        message=msg,
        summary_reason=msg,
        retryable=NO,
        can_resume=can_resume,
        session_locked=False,
        next_step=next_step,
        startup_failed=True,
        exit_code=run.get("exit_code"),
    )


def _resolve_code(
    run: dict,
    *,
    structured_codes: set[str],
    combined: str,
    structured_combined: str,
    startup_failed: bool,
    progress_seen: bool,
    reply_empty: bool,
) -> str:
    # 1. Runner/worker lifecycle interrupts & timeouts.
    if "执行超时，进程组已停止" in combined:
        return "timeout"
    if "服务停止，进程组已停止" in combined or "服务曾中断，未自动重跑" in combined:
        return "interrupted"

    # 2. Active-writer busy vs explicit permanent lock (explicit lock beats cyberPolicy).
    if _SESSION_BUSY_RE.search(combined):
        return "session_busy"
    mapped_structured = {_STRUCTURED_CODE_MAP[tok] for tok in structured_codes if tok in _STRUCTURED_CODE_MAP}
    if "session_locked" in mapped_structured or _SESSION_LOCKED_RE.search(combined):
        return "session_locked"

    # 3. Structured error codes (preferred over text matching).
    if run.get("permission_denied"):
        return "permission_denied"
    for candidate in _STRUCTURED_PRIORITY:
        if candidate in mapped_structured:
            return candidate

    # 4. Text fallback (only when structured codes did not classify).
    for code, pattern in _TEXT_FALLBACK_RULES:
        if pattern.search(combined):
            return code
    if startup_failed and "no such file or directory" in combined.lower():
        return "launch_failed"

    # 5. Progress-only termination and protocol framing failures.
    if progress_seen and reply_empty:
        return "progress_only"
    structured_lines = [line.strip() for line in structured_combined.splitlines() if line.strip()]
    only_generic_tokens = bool(structured_lines) and all(
        _GENERIC_PROTOCOL_TOKEN_RE.fullmatch(line) for line in structured_lines
    )
    if (
        _PROTOCOL_FRAMING_RE.search(structured_combined)
        or only_generic_tokens
        or (run.get("exit_code") == 0 and not run.get("protocol_success") and not structured_lines)
    ):
        return "protocol_error"
    return "unknown_error"


def _describe_failure(
    code: str,
    *,
    agent: str,
    combined: str,
    startup_failed: bool,
    exit_code: int | None,
) -> tuple[str, str, str]:
    """Return (retryable, message, next_step) from controlled sanitized templates."""
    mention = _agent_mention_hint(agent)
    lowered = combined.lower()

    if code == "session_locked":
        return NO, "原会话已永久锁定，无法继续。", "请另建任务卡重新发起。"
    if code == "session_busy":
        return NO, "原会话正被其他进程占用。", f"请关闭占用该会话的窗口后再用 {mention} 继续。"
    if code == "policy_blocked":
        return NO, "触发安全策略，任务已中断。", ""
    if code == "permission_denied":
        if startup_failed:
            return NO, "本地可执行文件或目录权限受限。", f"请在本机检查路径与权限后用 {mention} 重试。"
        return NO, f"{agent} 有工具操作因权限被拒绝或跳过，本次验收未通过。", f"请检查权限配置后用 {mention} 继续。"
    if code == "model_unavailable":
        return NO, "所选模型不可用，请检查模型配置。", f"修正配置后可用 {mention} 重试。"
    if code == "config_error":
        if "invalid transport" in lowered:
            match = _MCP_SERVER_RE.search(combined)
            target = f"invalid transport：mcp_servers.{match.group(1)}" if match else "invalid transport"
            return NO, f"MCP 配置无效（{target}），请检查本机配置。", f"修正本机配置后用 {mention} 重试。"
        if any(tok in lowered for tok in ("unrecognized option", "unexpected argument", "unknown option", "unknown flag")):
            return NO, "CLI 启动参数不被当前版本识别。", f"请检查本机 config.toml 后用 {mention} 重试。"
        return NO, "CLI 配置文件读取或解析失败。", f"请在本机检查配置与权限后用 {mention} 重试。"
    if code == "auth_failed":
        if re.search(r"billing[_ ]?error|credit\s+balance|insufficient[_ ]?quota", combined, re.I):
            return NO, "账号额度或计费受限。", f"请检查账户余额或套餐状态后用 {mention} 重试。"
        return NO, "CLI 登录态或鉴权失败。", f"请在本机重新登录或检查凭据后用 {mention} 重试。"
    if code == "rate_limited":
        return YES, "触发接口限流或服务过载。", f"请稍后用 {mention} 继续。"
    if code == "network_error":
        return YES, "执行期间网络中断或上游连接异常。", f"请确认网络可用后用 {mention} 继续。"
    if code == "session_resume_failed":
        return NO, "会话无法恢复或未确认恢复原会话。", f"请核对原会话状态后用 {mention} 重试或另建任务卡。"
    if code == "launch_failed":
        return NO, "CLI 可执行文件或本地路径不存在。", f"请在本机核对路径后用 {mention} 重试。"
    if code == "timeout":
        return NO, "执行超时，进程组已停止。", f"请核对工作区改动后用 {mention} 继续或拆分任务。"
    if code == "interrupted":
        return NO, "服务中断，进程组已停止。", f"请核对工作区现状后用 {mention} 继续。"
    if code == "progress_only":
        return NO, "仅输出执行进度就结束，未返回最终结果。", f"原会话仍可继续，请用 {mention} 让其继续完成。"
    if code == "protocol_error":
        if exit_code == 0:
            return NO, "进程退出码为 0 但协议未确认完成。", f"原会话状态未确认，请核对现状后决定用 {mention} 续聊或另建任务卡。"
        return NO, "协议未确认完成（流提前关闭或缺少有效结果）。", f"请查看本机日志后用 {mention} 继续。"
    return UNKNOWN, "遇到未识别的异常，未自动重试且原会话状态未知。", f"请查看本机日志排查后再用 {mention} 续聊或另建任务卡。"


def classify_run_failure(
    run: dict,
    *,
    stderr_text: str | None = None,
    readable_reply: str = "",
    final_readable_reply: str = "",
    has_progress: bool | None = None,
) -> RunFailure | None:
    """Classify a failed or incomplete run into a unified sanitized RunFailure."""
    raw_error = str(run.get("error") or "")
    raw_protocol = str(run.get("protocol_error") or "")
    exit_code = run.get("exit_code")
    protocol_ok = bool(run.get("protocol_success"))
    permission_denied = bool(run.get("permission_denied"))
    prelaunch = bool(run.get("prelaunch_failure"))
    raw_answer = str(run.get("answer") or "")
    raw_final = str(run.get("final_answer", raw_answer) or "")

    progress_seen = (
        bool(has_progress)
        if has_progress is not None
        else bool(run.get("progress_seen") or has_progress_output(raw_answer) or has_progress_output(raw_final))
    )
    reply_empty = not readable_reply.strip() and not final_readable_reply.strip()
    verdict = run.get("verdict") or {}

    protocol_succeeded = (
        not prelaunch
        and exit_code == 0
        and protocol_ok
        and not raw_error
        and not permission_denied
    )
    is_progress_only_success = (
        protocol_succeeded
        and progress_seen
        and reply_empty
        and verdict.get("task_outcome") != "ready_for_review"
    )
    if protocol_succeeded and not is_progress_only_success:
        return None

    if prelaunch:
        return _classify_prelaunch(run)

    agent = run.get("agent") or UNKNOWN
    if stderr_text is None:
        stderr_text = read_local_stderr(run)

    error_events = run.get("error_events") or []
    structured_codes = _extract_structured_codes(error_events)
    event_parts = _flatten_error_events(error_events)
    structured_combined = "\n".join(part for part in (*event_parts, raw_protocol, raw_error) if part)
    combined = "\n".join(part for part in (stderr_text, structured_combined) if part)
    startup_failed = not run.get("session_id") and reply_empty

    code = _resolve_code(
        run,
        structured_codes=structured_codes,
        combined=combined,
        structured_combined=structured_combined,
        startup_failed=startup_failed,
        progress_seen=progress_seen,
        reply_empty=reply_empty,
    )
    stage = _detect_stage(run, code, startup_failed=startup_failed)
    from .executors import find_executor
    source = (
        "runner" if code == "timeout"
        else "worker" if code == "interrupted"
        else (agent if find_executor(agent) is not None else UNKNOWN)
    )
    retryable, message, next_step = _describe_failure(
        code,
        agent=agent,
        combined=combined,
        startup_failed=startup_failed,
        exit_code=exit_code,
    )
    session_locked = code == "session_locked"
    can_resume = _default_can_resume(run, code, startup_failed=startup_failed)

    return RunFailure(
        source=source,
        stage=stage,
        code=code,
        message=sanitize_text(message),
        summary_reason=sanitize_text(message),
        retryable=retryable,
        can_resume=can_resume,
        session_locked=session_locked,
        next_step=sanitize_text(next_step),
        startup_failed=startup_failed,
        exit_code=exit_code,
        auto_retry_attempts=int(run.get("execution_retry_attempts") or 0),
        auto_retry_exhausted=bool(run.get("execution_retry_exhausted", False)),
        auto_retry_skipped_reason=sanitize_text(str(run.get("execution_retry_skipped_reason") or "")),
    )


def can_safely_auto_retry(
    run: dict,
    failure: RunFailure | None,
    *,
    has_live_steers: bool = False,
    has_partial_answer: bool = False,
) -> tuple[bool, str]:
    """Allow bounded auto-retry ONLY for explicitly replay-safe transient network/rate-limit errors."""
    if failure is None:
        return False, ""
    if failure.code not in AUTO_RETRYABLE_CODES or failure.retryable != YES:
        return False, ""
    if failure.session_locked or run.get("prelaunch_failure"):
        return False, ""
    if has_partial_answer:
        return False, "本轮已有部分成果，为避免重复执行未自动重试"
    if run.get("side_effects_observed") or run.get("permission_denied"):
        return False, "本轮已有工具操作，为避免重复执行未自动重试"
    if has_live_steers:
        return False, "本轮已接收补充指令，为避免重复执行未自动重试"
    if run.get("error") or run.get("malformed_events") or run.get("replay_safe") is not True:
        return False, "执行结果或事件流不完整，无法确认无副作用，未自动重试"
    return True, ""


def format_failure_summary(run: dict, failure: RunFailure, *, max_chars: int = 200) -> str:
    """Concise Notion 运行摘要 containing only Agent and error code."""
    agent = run.get("agent") or failure.source or "Agent"
    label = "启动失败" if (failure.startup_failed or failure.stage in (STAGE_PRELAUNCH, STAGE_STARTUP)) else "失败"
    return f"{agent} {label} [{failure.code}]"[:max_chars]


def format_failure_markdown(run: dict, failure: RunFailure, *, partial_answer: str = "") -> str:
    """Concise 1-2 sentence natural-language Notion failure display shared across all run types."""
    automatic = run.get("automatic")
    step = run.get("prelaunch_failure")

    if step:
        text = f"Agent 尚未启动，失败环节为{sanitize_text(str(step))}。请核对并修正该环节，再新增评论用 @ 点名 Agent 重试。"
        if problem := run.get("workspace_problem"):
            text += "\n\n" + sanitize_text(str(problem))
        return text

    prefix = (
        f"自动{automatic.get('kind') or '转派'}失败："
        if automatic
        else ("Agent 启动失败：" if failure.startup_failed else "")
    )
    cause = failure.message.rstrip("。")
    tail_parts = []
    if failure.auto_retry_exhausted and failure.auto_retry_attempts > 0:
        tail_parts.append(f"已自动重试 {failure.auto_retry_attempts} 次仍失败")
    elif failure.auto_retry_skipped_reason:
        tail_parts.append(failure.auto_retry_skipped_reason.rstrip("。"))
    first_sentence = f"{prefix}{cause}"
    if tail_parts:
        first_sentence += "（" + "；".join(tail_parts) + "）"
    first_sentence += "。"

    sentences = [first_sentence]
    if failure.next_step and failure.next_step.rstrip("。") not in first_sentence:
        sentences.append(failure.next_step.rstrip("。") + "。")
    text = "".join(sentences)

    clean_partial = sanitize_text(partial_answer.strip())
    if clean_partial:
        text += "\n\n---\n\n已保留的部分成果：\n\n" + clean_partial
    return text


def format_failure_reply_notice(run: dict, failure: RunFailure) -> str:
    if step := run.get("prelaunch_failure"):
        return f"Agent 尚未启动（{sanitize_text(str(step))}），详情已写入正文「对话记录」。"
    if automatic := run.get("automatic"):
        label = "自动" + str(automatic.get("kind") or "转派")
        return f"{label}失败（{failure.code}），详情已写入正文「对话记录」。"
    if failure.startup_failed:
        return f"Agent 启动失败（{failure.code}），详情已写入正文「对话记录」。"
    agent = run.get("agent") or "Agent"
    return f"{agent} 失败（{failure.code}），详情已写入正文「对话记录」。"
