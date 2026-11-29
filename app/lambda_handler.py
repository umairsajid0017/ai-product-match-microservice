"""
AWS Lambda entrypoints.

Handlers import apps lazily so ApiFunction does not load the heavy search stack.
"""

from __future__ import annotations

import json


def api_handler(event, context):
    from mangum import Mangum
    from app.main_api import app as api_app

    return Mangum(api_app, lifespan="auto")(event, context)


def handler(event, context):
    from mangum import Mangum
    from app.main import app as full_app

    return Mangum(full_app, lifespan="auto")(event, context)


def worker_handler(event, context):
    """SQS consumer for embedding jobs — processes records in high-throughput batches."""
    from app.workers.embedding_worker import process_batch

    records = event.get("Records", [])
    if not records:
        return {"batchItemFailures": []}

    return process_batch(records)
