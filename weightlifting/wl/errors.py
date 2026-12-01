"""统一的业务错误类型。

ApiError 携带 HTTP 状态码、错误码与可选 details；
rules.RuleError 是它的子类，因此引擎、规则、HTTP 层都可以用同一套
异常处理与错误响应结构。
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class ApiError(Exception):
    """业务错误，HTTP 层据此返回状态码与统一错误体。"""

    def __init__(self, status: int, code: str, message: str,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return body
