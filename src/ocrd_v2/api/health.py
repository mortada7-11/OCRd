"""Health, readiness and metrics of the API. They need no key and count against no limit."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..job_queue import JobQueue
from ..telemetry import metrics
from ..telemetry.health import (
    ALIVE,
    LIVENESS_PATH,
    METRICS_PATH,
    READINESS_PATH,
    Readiness,
)
from ..telemetry.service_checks import queue_depths

router = APIRouter(tags=["operations"])


class HealthOut(BaseModel):
    status: Literal["ok"]


class DependencyOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: Literal["available", "unavailable"]


class ReadinessOut(BaseModel):
    status: Literal["ready", "unavailable"]
    dependencies: dict[str, DependencyOut] = Field(
        description="`database`, `queue` and `storage`. The service's logs say what is wrong."
    )


def api_metrics(queue: JobQueue) -> metrics.CollectorRegistry:
    """What this process counts, and the length of the shared ``queue``."""
    registry = metrics.CollectorRegistry()
    registry.register(metrics.REGISTRY)
    registry.register(queue_depths(queue))
    return registry


@router.get(LIVENESS_PATH, summary="Whether the process is alive")
async def healthz() -> HealthOut:
    return HealthOut.model_validate(ALIVE)


@router.get(
    READINESS_PATH,
    response_model=ReadinessOut,
    responses={503: {"model": ReadinessOut, "description": "A dependency is unavailable."}},
    summary="Whether the service can do its work",
)
def readyz(request: Request, response: Response) -> object:
    readiness: Readiness = request.app.state.readiness
    report = readiness.check()
    response.status_code = 200 if report.ready else 503
    return report.as_json()


@router.get(
    METRICS_PATH,
    response_class=Response,
    responses={200: {"content": {"application/openmetrics-text": {}}}},
    summary="Metrics for Prometheus",
    description="In the OpenMetrics text format, with trace exemplars.",
)
def scrape(request: Request) -> Response:
    content = metrics.exposition(request.app.state.metrics)
    return Response(content, headers={"Content-Type": metrics.CONTENT_TYPE})
