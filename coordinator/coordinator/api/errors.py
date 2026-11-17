"""Единый вид ошибок API: `{"code": ..., "detail": ...}` (схема ErrorResponse из shared)."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from shared.protocol import ErrorResponse


class ApiError(Exception):
    """Ошибка, которую нужно вернуть клиенту. Сообщение не должно содержать секретов."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.headers = headers


def error_response(exc: ApiError) -> JSONResponse:
    body = ErrorResponse(code=exc.code, detail=exc.detail)
    return JSONResponse(body.model_dump(), status_code=exc.status_code, headers=exc.headers)


async def _handle(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(exc)


async def _validation(_: Request, exc: Exception) -> JSONResponse:
    """422 без присланных значений: стандартный ответ FastAPI повторяет поле `input`, и пароль
    из тела запроса входа вернулся бы клиенту (и в его журналы). Остаются тип, место и описание."""
    assert isinstance(exc, RequestValidationError)
    errors = [{"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


def install(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _handle)
    app.add_exception_handler(RequestValidationError, _validation)
