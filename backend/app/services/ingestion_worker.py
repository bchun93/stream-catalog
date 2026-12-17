"""Background drain for the inbound S3 queue. Stays quiet when the queue URL is unset."""

from __future__ import annotations

import logging
import threading

from app.config import settings
from app.services.ingestion_consumer import IngestionQueueError, drain_ingestion_queue

logger = logging.getLogger(__name__)

_stop = threading.Event()
_thread: threading.Thread | None = None


def _run() -> None:
    while not _stop.is_set():
        try:
            drain_ingestion_queue(max_messages=10, wait_time_seconds=10)
        except IngestionQueueError:
            logger.warning("Stopping inbound ingestion worker: queue URL is unset.")
            return
        except Exception:
            logger.exception("Inbound ingestion drain failed")
            _stop.wait(5)


def start_ingestion_worker() -> None:
    global _thread
    if not (settings.ingestion_sqs_queue_url or "").strip():
        logger.info(
            "INGESTION_SQS_QUEUE_URL is unset. New inbound objects will not be "
            "registered until an S3 event queue is configured. The one-time scan still works."
        )
        return
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_run, name="inbound-ingestion", daemon=True)
    _thread.start()
    logger.info("Inbound ingestion worker started")


def stop_ingestion_worker() -> None:
    _stop.set()
