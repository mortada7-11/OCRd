"""What the API and the workers check and measure of the servers they share.

This is apart from ``health`` because the web UI, which has no such servers, needs none of these
packages.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

from ..database import connect
from ..errors import ConfigurationError
from ..job_queue import JobQueue, Stage
from ..storage import StorageBackend
from . import metrics
from .health import CHECK_SECONDS, Check, Dependency, TimeLimited


def service_checks(
    database: Engine, queue: JobQueue, storage: StorageBackend
) -> dict[Dependency, Check]:
    """The checks of what the API and every worker need."""
    # A connection of its own: those of ``database`` can all be in use.
    unpooled = connect(database.url, pooled=False)

    def check_database() -> None:
        with unpooled.connect() as conn:
            if conn.dialect.name != "postgresql":
                conn.execute(text("SELECT 1"))
            elif conn.scalar(text("SHOW transaction_read_only")) == "on":
                raise ConfigurationError("The database is read-only, as a standby server is.")

    return {
        Dependency.DATABASE: check_database,
        Dependency.QUEUE: queue.check,
        Dependency.STORAGE: storage.check,
    }


def queue_depths(queue: JobQueue) -> metrics.QueueDepthCollector:
    """The metric of ``queue``'s length, which gives up on a server that does not answer."""
    depths = TimeLimited(lambda: {stage.value: queue.depth(stage) for stage in Stage})
    return metrics.QueueDepthCollector(lambda: depths.start().result(CHECK_SECONDS))
