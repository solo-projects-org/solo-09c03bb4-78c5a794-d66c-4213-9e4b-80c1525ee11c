"""领域与 HTTP 共用的错误类型。

service 层抛出这些异常，main 层统一转成 JSON 响应。
响应体同时带 ``detail``（FastAPI 惯例）和 ``error.code/message``，
方便不同风格的调用方处理。
"""

from __future__ import annotations


class ApiError(Exception):
    status_code: int = 400
    code: str = "bad_request"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class ValidationFailed(ApiError):
    status_code = 422
    code = "validation_failed"


class PlateNotFound(ApiError):
    status_code = 404
    code = "plate_not_found"

    def __init__(self, plate_no: str) -> None:
        super().__init__(f"未找到板号 {plate_no!r} 的钢板", code=self.code)
        self.plate_no = plate_no


class InspectionNotFound(ApiError):
    status_code = 404
    code = "inspection_not_found"

    def __init__(self, plate_no: str, seq: int) -> None:
        super().__init__(f"钢板 {plate_no!r} 上未找到检验序号 {seq}", code=self.code)
        self.plate_no = plate_no
        self.seq = seq


class PlateAlreadyExists(ApiError):
    status_code = 409
    code = "plate_already_exists"

    def __init__(self, plate_no: str) -> None:
        super().__init__(f"板号 {plate_no!r} 已登记", code=self.code)
        self.plate_no = plate_no


class SeqConflict(ApiError):
    status_code = 409
    code = "seq_conflict"

    def __init__(self, plate_no: str, seq: int) -> None:
        super().__init__(
            f"钢板 {plate_no!r} 上检验序号 {seq} 已存在（板内序号唯一，撤单后也不复用）",
            code=self.code,
        )
        self.plate_no = plate_no
        self.seq = seq


class AccountingFailed(ApiError):
    status_code = 500
    code = "accounting_failed"
