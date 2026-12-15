from typing import Literal

from pydantic import BaseModel, Field


class LivenessResponse(BaseModel):
    status: Literal["ok"] = "ok"


class DependencyStatus(BaseModel):
    status: Literal["ok", "unavailable"]
    error: str | None = Field(
        default=None,
        description="Short error description when the dependency is unavailable.",
        examples=["ConnectionError: Error 111 connecting to redis:6379. Connection refused."],
    )


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    dependencies: dict[str, DependencyStatus]
