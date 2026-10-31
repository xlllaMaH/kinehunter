"""Идемпотентность POST агента: повтор с тем же `idempotency_key` возвращает тот же ответ.

Агент повторяет запрос, если не получил ответ (at-least-once). Координатор кладёт ответ в Redis
на 10 минут и при повторе отдаёт его, не выполняя запрос заново. Ключ действует в пределах
агента и маршрута; тот же ключ с другим телом это ошибка клиента; два одновременных запроса с
одним ключом не выполняются параллельно. Кэшируются успешные ответы и 409 (конфликт владения
блоком тоже ответ, который повтору надо вернуть тем же). Ошибки аутентификации, валидации и
сервера не кэшируются. Недоступный Redis идемпотентность отключает, запрос выполняется как
обычно: репозитории и так безопасны к повторам.

Два тонких места. Успешный ответ кэшируется в фоновой задаче, уже после фиксации транзакции:
иначе повтор мог бы получить «успех», которого в базе нет. А `ApiError` обёртка пробрасывает
дальше, а не превращает в ответ: откат транзакции происходит, только если исключение проходит
через зависимость сессии.

Ответ регистрации сюда не попадает: в нём секретный токен, а Redis хранит только то, что можно
потерять, и не секреты.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.background import BackgroundTask

from coordinator.api.deps import authenticate_worker
from coordinator.api.errors import ApiError, error_response
from coordinator.security import hash_token

logger = logging.getLogger(__name__)

LOCK_SECONDS = 30
_CACHEABLE = {*range(200, 300), 409}
_KEY_FIELD = "idempotency_key"


def _fingerprint(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


async def _body_key(request: Request) -> tuple[bytes, str | None]:
    body = await request.body()
    try:
        data = json.loads(body)
    except ValueError:
        return body, None
    key = data.get(_KEY_FIELD) if isinstance(data, dict) else None
    # неподходящий ключ пропускаем: проверку и 422 сделает сама схема запроса
    return body, key if isinstance(key, str) and 0 < len(key) <= 64 else None


def _replay(cached: dict[str, Any]) -> Response:
    return Response(
        content=cached["body"],
        status_code=cached["status"],
        media_type=cached["media_type"],
        headers={"Idempotent-Replayed": "true"},
    )


def _cacheable_body(response: Response) -> bool:
    """Обычный ответ с готовым телом (не потоковый): FastAPI отдаёт его как Response."""
    return response.status_code in _CACHEABLE and isinstance(getattr(response, "body", None), bytes)


def _entry(who: str, fingerprint: str, response: Response) -> str:
    return json.dumps(
        {
            "who": who,
            "fingerprint": fingerprint,
            "status": response.status_code,
            "media_type": response.headers.get("content-type", "application/json"),
            "body": bytes(response.body).decode("utf-8"),
        }
    )


class IdempotentRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            redis = getattr(request.app.state, "redis", None)
            worker_id = request.path_params.get("worker_id")
            authorization = request.headers.get("authorization")
            body, key = await _body_key(request)
            if (
                redis is None
                or not str(worker_id).isdigit()
                or key is None
                or authorization is None
            ):
                return await original(request)

            ttl = request.app.state.settings.idempotency_ttl_s
            base = f"idem:{self.path}:{worker_id}:{key}"
            lock = f"{base}:lock"
            who = hash_token(authorization)  # токен целиком в Redis не попадает
            fingerprint = _fingerprint(body)

            async def store(response: Response, *, unlock: bool) -> None:
                try:
                    await redis.set(base, _entry(who, fingerprint, response), ex=ttl)
                except Exception as exc:
                    logger.warning("idempotency: redis write failed: %s", type(exc).__name__)
                if unlock:
                    await release()

            async def release() -> None:
                try:
                    await redis.delete(lock)
                except Exception as exc:
                    logger.warning("idempotency: redis unlock failed: %s", type(exc).__name__)

            try:
                raw = await redis.get(base)
            except Exception as exc:
                logger.warning("idempotency: redis read failed: %s", type(exc).__name__)
                return await original(request)
            if raw is not None:
                cached = json.loads(raw)
                if cached["who"] == who:  # повтор от того же агента с тем же токеном
                    # токен могли заменить после первого запроса: кэш не обходит проверку
                    async with request.app.state.session_factory() as session:
                        await authenticate_worker(session, int(worker_id), authorization)
                    if cached["fingerprint"] != fingerprint:
                        return error_response(
                            ApiError(
                                422,
                                "idempotency_key_reused",
                                "this idempotency_key was used with a different request body",
                            )
                        )
                    return _replay(cached)
                # другой токен: ответ чужой сессии не отдаём, запрос пойдёт на проверку как обычно

            try:
                locked = await redis.set(lock, "1", nx=True, ex=LOCK_SECONDS)
            except Exception as exc:
                logger.warning("idempotency: redis lock failed: %s", type(exc).__name__)
                return await original(request)
            if not locked:
                return error_response(
                    ApiError(
                        409,
                        "request_in_progress",
                        "a request with this idempotency_key is still being processed",
                        headers={"Retry-After": "1"},
                    )
                )

            try:
                response = await original(request)
            except ApiError as exc:
                # Отказ: транзакция откатится, пока исключение идёт вверх. 409 запоминаем (он ничего
                # не записывает), остальные отказы нет. Исключение пробрасываем дальше как есть.
                if exc.status_code in _CACHEABLE:
                    await store(error_response(exc), unlock=False)
                await release()
                raise
            except BaseException:
                await release()
                raise

            if _cacheable_body(response):
                # Запоминаем уже после фиксации транзакции (она закрывается до отправки ответа);
                # замок держим до этого момента, чтобы параллельный повтор не обогнал запись.
                response.background = BackgroundTask(store, response, unlock=True)
            else:
                await release()
            return response

        return handler
