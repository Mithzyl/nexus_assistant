"""Typed failures raised by the NexusPilot client.

The distinction that matters to callers is not the HTTP number but what may be
retried: authentication and permission failures are permanent, unavailable and
throttled are retryable, and a mid-stream disconnect is neither - it is a resume.
"""


class NexusError(Exception):
    """Base class carrying a stable code for API responses and logs."""

    code = "nexus_error"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class NexusAuthError(NexusError):
    """The application credential is missing, revoked, or expired."""

    code = "nexus_application_unauthenticated"


class NexusPermissionError(NexusError):
    """The application is not allowed this model, tool, principal or resource."""

    code = "nexus_permission_denied"


class NexusNotFoundError(NexusError):
    """The remote run, workflow, principal or resource does not exist."""

    code = "nexus_resource_not_found"


class NexusInvalidRequestError(NexusError):
    """NexusPilot rejected the request payload; resending it unchanged will fail again."""

    code = "nexus_invalid_request"


class NexusConflictError(NexusError):
    """An idempotency or state conflict; the caller must reconcile before retrying."""

    code = "nexus_conflict"


class NexusContextWindowError(NexusInvalidRequestError):
    """The selected model cannot accept this input plus its reserved output."""

    code = "model_context_window_exceeded"
    public_message = "这次要读的内容太长了，请缩短资料或分开提问。"


class NexusWindowConfigurationError(NexusError):
    """A routed model is missing the window needed to decide whether it can receive input."""

    code = "model_context_window_unconfigured"
    public_message = "助手的模型设置尚未就绪，请稍后再试。"


# Only these public reasons can identify a routing refusal. An unclassified
# gateway failure could have occurred after dispatch and must stay uncertain.
ADMISSION_MESSAGES = {
    "provider_not_configured": "暂时没有可用的模型，请稍后再试。",
    "model_not_allowed": "当前应用没有使用这个模型的权限。",
    "unsupported_capability": "当前模型暂不支持这项请求，请换个方式提问。",
    "rate_limited": "请求较多，请稍后再试。",
    "budget_exceeded": "助手的使用额度已用完，请联系管理员。",
    "insufficient_quota": "助手的使用额度已用完，请联系管理员。",
}


class NexusAdmissionError(NexusError):
    """Preserve a recognized refusal without copying private upstream messages."""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        """Allow the caller to offer a later retry only for a temporary refusal."""
        super().__init__(ADMISSION_MESSAGES[code], code=code)
        self.retryable = retryable and code in {"rate_limited", "provider_not_configured"}


PUBLIC_NEXUS_MESSAGES = {
    **ADMISSION_MESSAGES,
    NexusAuthError.code: "助手的连接凭据已失效，请联系管理员。",
    NexusPermissionError.code: "助手没有执行这项操作的权限，请联系管理员。",
    NexusConflictError.code: "请求状态有变化，请先查看原结果。",
    NexusContextWindowError.code: NexusContextWindowError.public_message,
    NexusWindowConfigurationError.code: NexusWindowConfigurationError.public_message,
}


class NexusTimeoutError(NexusError):
    """A deadline expired with an unknown remote outcome."""

    code = "nexus_timeout"
    retryable = True


class NexusUnavailableError(NexusError):
    """NexusPilot or a dependency was unreachable or reported a temporary failure."""

    code = "nexus_unavailable"
    retryable = True


class NexusProtocolError(NexusError):
    """The remote response did not match the agreed contract.

    Raised for a malformed SSE frame, a dropped stream, or a payload without the
    identifiers needed to resume. It is never treated as a successful result.
    """

    code = "nexus_protocol_error"


class NexusMemoryError(NexusError):
    """Retain a documented memory failure without exposing the upstream response body."""

    def __init__(self, code: str, status_code: int) -> None:
        """Preserve actionable memory codes and statuses, never arbitrary remote messages."""
        super().__init__('记忆操作未完成：请根据当前状态刷新或重试。', code=code)
        self.status_code = status_code
        self.retryable = status_code == 503


def public_nexus_message(error: NexusError) -> str:
    """Use only local wording in HTTP and streamed failures, including during gateway restarts."""
    if isinstance(error, NexusMemoryError):
        return str(error)
    if isinstance(error, NexusTimeoutError):
        return "等待时间较长，请先查看原结果，避免重复提交。"
    return PUBLIC_NEXUS_MESSAGES.get(error.code, "这次请求未能完成，请稍后再试。")


STATUS_MAP: dict[int, type[NexusError]] = {
    400: NexusInvalidRequestError,
    401: NexusAuthError,
    403: NexusPermissionError,
    404: NexusNotFoundError,
    409: NexusConflictError,
    422: NexusInvalidRequestError,
    429: NexusUnavailableError,
    502: NexusUnavailableError,
    503: NexusUnavailableError,
    504: NexusTimeoutError,
}


def error_for_status(status_code: int, detail: str) -> NexusError:
    """Map an HTTP status to the narrowest error type the caller can act on."""

    return STATUS_MAP.get(status_code, NexusProtocolError)(detail)
