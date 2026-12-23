from enum import IntEnum


class ErrorCode(IntEnum):
    OK = 0

    # 认证
    AUTH_FAILED = 1001
    SESSION_EXPIRED = 1002

    # 连接
    SSH_TIMEOUT = 2001
    SSH_REFUSED = 2002
    SERVER_NOT_CONNECTED = 2003
    SERVER_ALREADY_EXISTS = 2004

    # 文件
    PATH_NOT_FOUND = 3001
    PATH_INVALID = 3002
    PERMISSION_DENIED = 3003
    DIR_NOT_EMPTY = 3004

    # 任务
    TASK_CANCELLED = 4001
    TASK_TIMEOUT = 4002

    # 系统
    INTERNAL_ERROR = 5001
    SERVICE_BUSY = 5002


ERROR_MESSAGES = {
    ErrorCode.OK: "ok",
    ErrorCode.AUTH_FAILED: "认证失败",
    ErrorCode.SESSION_EXPIRED: "会话已过期",
    ErrorCode.SSH_TIMEOUT: "连接超时",
    ErrorCode.SSH_REFUSED: "连接被拒绝",
    ErrorCode.SERVER_NOT_CONNECTED: "目标服务器未连接",
    ErrorCode.SERVER_ALREADY_EXISTS: "服务器已存在",
    ErrorCode.PATH_NOT_FOUND: "路径不存在",
    ErrorCode.PATH_INVALID: "路径非法",
    ErrorCode.PERMISSION_DENIED: "权限不足",
    ErrorCode.DIR_NOT_EMPTY: "目录非空",
    ErrorCode.TASK_CANCELLED: "任务已取消",
    ErrorCode.TASK_TIMEOUT: "任务超时",
    ErrorCode.INTERNAL_ERROR: "服务器内部错误",
    ErrorCode.SERVICE_BUSY: "服务繁忙",
}


class ApiError(Exception):
    def __init__(self, code: ErrorCode, message: str | None = None):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "未知错误")
        super().__init__(self.message)
