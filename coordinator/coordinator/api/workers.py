"""API агента: регистрация и (дальше) heartbeat, lease, progress и остальное."""

from typing import Annotated

from fastapi import APIRouter, Header, Request
from shared.protocol import RegisterRequest, RegisterResponse

from coordinator.api.deps import SessionDep
from coordinator.api.errors import ApiError
from coordinator.config import Settings
from coordinator.db.repo import workers
from coordinator.security import issue_token, secrets_match

router = APIRouter(prefix="/api/workers", tags=["workers"])


def _check_enrollment_key(settings: Settings, supplied: str | None) -> None:
    expected = settings.agent_enrollment_key
    if expected is None:
        raise ApiError(503, "enrollment_disabled", "agent registration is not configured")
    if supplied is None or not secrets_match(supplied, expected.get_secret_value()):
        raise ApiError(401, "bad_enrollment_key", "invalid enrollment key")


@router.post("/register", response_model=RegisterResponse)
async def register(
    body: RegisterRequest,
    request: Request,
    session: SessionDep,
    enrollment_key: Annotated[str | None, Header(alias="X-Enrollment-Key")] = None,
) -> RegisterResponse:
    """Находит или создаёт агента по имени и выдаёт новый токен.

    Повторная регистрация того же агента выдаёт новый токен, а старый перестаёт работать.
    """
    settings: Settings = request.app.state.settings
    _check_enrollment_key(settings, enrollment_key)
    registration = await workers.register(
        session, name=body.name, threads=body.threads, version=body.version
    )
    worker_id = registration.worker.id
    token, token_hash = issue_token(worker_id)
    await workers.set_token_hash(session, worker_id, token_hash)
    return RegisterResponse(
        worker_id=worker_id, token=token, heartbeat_interval_s=settings.heartbeat_interval_s
    )
