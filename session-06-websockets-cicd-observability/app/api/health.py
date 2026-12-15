import logging

from fastapi import APIRouter, Depends, Response, status
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.mongo import get_mongo_client
from app.db.redis import get_redis_client
from app.db.session import get_db
from app.schemas.health import DependencyStatus, LivenessResponse, ReadinessResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_CONNECTION_ERRORS = (OSError, TimeoutError)


def _unavailable(dependency: str, exc: Exception) -> DependencyStatus:
    logger.warning("Readiness check failed for %s: %s", dependency, exc, exc_info=True)
    return DependencyStatus(status="unavailable", error=f"{type(exc).__name__}: {exc}")


async def _check_postgres(db: AsyncSession) -> DependencyStatus:
    try:
        await db.execute(text("SELECT 1"))
    except (SQLAlchemyError, *_CONNECTION_ERRORS) as exc:
        return _unavailable("postgres", exc)
    return DependencyStatus(status="ok")


async def _check_mongo() -> DependencyStatus:
    try:
        await get_mongo_client().admin.command("ping")
    except (PyMongoError, *_CONNECTION_ERRORS) as exc:
        return _unavailable("mongo", exc)
    return DependencyStatus(status="ok")


async def _check_redis() -> DependencyStatus:
    try:
        await get_redis_client().ping()
    except (RedisError, *_CONNECTION_ERRORS) as exc:
        return _unavailable("redis", exc)
    return DependencyStatus(status="ok")


@router.get("/health", response_model=LivenessResponse, summary="Liveness probe")
async def health() -> LivenessResponse:
    """Report that this process is running. Checks no dependency."""
    return LivenessResponse()


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def ready(response: Response, db: AsyncSession = Depends(get_db)) -> ReadinessResponse:
    dependencies = {
        "postgres": await _check_postgres(db),
        "mongo": await _check_mongo(),
        "redis": await _check_redis(),
    }
    unhealthy = [name for name, dep in dependencies.items() if dep.status == "unavailable"]
    if unhealthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        logger.error("Readiness probe failed: %s unavailable", ", ".join(unhealthy))
        return ReadinessResponse(status="not_ready", dependencies=dependencies)
    return ReadinessResponse(status="ready", dependencies=dependencies)
