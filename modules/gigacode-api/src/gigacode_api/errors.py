"""Errors safe to return to API clients (never include raw CLI output)."""


class ApiError(Exception):
    def __init__(
        self, message: str, status_code: int = 400,
        code: str = "invalid_request_error", param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.param = param
