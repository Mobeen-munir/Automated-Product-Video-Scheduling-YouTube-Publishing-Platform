"""Standalone persistent background worker process for scheduled YouTube publishing."""

import logging
import signal
import sys
import time

from app.config import get_settings
from app.database import SessionLocal
from app.services.publisher import default_worker_id, run_worker_tick

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("autovid.worker")


def run_worker_forever(stop_flag: list[bool] | None = None) -> None:
    settings = get_settings()
    worker_id = default_worker_id()
    logger.info(
        "Starting AutoVid background worker (%s), poll interval %.1fs",
        worker_id,
        settings.worker_poll_interval_seconds,
    )

    running = True

    def _handle_signal(signum, _frame):
        nonlocal running
        logger.info("Received signal %s; shutting down worker gracefully...", signum)
        running = False

    if stop_flag is None:
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

    while running and (stop_flag is None or not stop_flag[0]):
        try:
            with SessionLocal() as db:
                processed = run_worker_tick(db, worker_id)
                if processed:
                    logger.info("Processed %d scheduled publish job(s).", processed)
        except Exception:
            logger.exception("Error in worker poll cycle")
        time.sleep(settings.worker_poll_interval_seconds)

    logger.info("Worker %s stopped.", worker_id)


if __name__ == "__main__":
    try:
        run_worker_forever()
    except KeyboardInterrupt:
        sys.exit(0)
