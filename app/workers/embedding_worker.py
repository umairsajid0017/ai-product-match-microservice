"""
Background / worker embedding processing.

On Lambda: SQS Worker invokes process_task().
Locally: BackgroundTasks can still call process_from_* helpers.
"""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import os

import httpx
from PIL import Image

from app.config import settings
from app.services.embedding_service import (
    generate_embedding_from_bytes,
    generate_embedding_from_path,
    generate_embeddings_from_images,
)
from app.services.pgvector_service import upsert_embedding, upsert_embeddings_batch
from app.services.url_fetcher import fetch_image_bytes
from app.services import sqs_queue


def notify_laravel_callback(product_id: str, status: str):
    """Fire-and-forget INDEXED/FAILED webhook to Laravel."""
    callback_url = settings.laravel_callback_url
    if not callback_url:
        return

    try:
        response = httpx.post(
            callback_url,
            json={"product_id": str(product_id), "status": status},
            headers={
                "X-Internal-API-Key": settings.internal_api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=10.0,
        )
        print(
            f"[Callback] Notified Laravel: product {product_id} -> {status} "
            f"(HTTP {response.status_code})"
        )
    except Exception as e:
        print(f"[Callback] Failed to notify Laravel for product {product_id}: {e}")


def _index(
    product_id: str,
    embedding: list[float],
    metadata: dict,
    image_url: str | None = None,
):
    meta = dict(metadata or {})
    if image_url:
        meta["image_url"] = image_url
    upsert_embedding(str(product_id), embedding, meta, image_url=image_url)


def process_from_path(product_id: str, image_path: str, metadata: dict):
    """Local-path embedding (dev / optional)."""
    try:
        embedding = generate_embedding_from_path(image_path)
        _index(product_id, embedding, metadata)
        print(f"[Worker] Indexed {product_id} from {image_path}")
        notify_laravel_callback(product_id, "INDEXED")
    except Exception as e:
        notify_laravel_callback(product_id, "FAILED")
        print(f"[Worker] Failed to index {product_id}: {e}")
        raise


def process_from_bytes(
    product_id: str,
    image_bytes: bytes,
    metadata: dict,
    image_url: str | None = None,
):
    """Embed from raw bytes."""
    try:
        embedding = generate_embedding_from_bytes(image_bytes)
        _index(product_id, embedding, metadata, image_url=image_url)
        print(f"[Worker] Indexed {product_id} from bytes")
        notify_laravel_callback(product_id, "INDEXED")
    except Exception as e:
        notify_laravel_callback(product_id, "FAILED")
        print(f"[Worker] Failed {product_id}: {e}")
        raise


def process_from_url(product_id: str, image_url: str, metadata: dict):
    """Download image from URL, embed, store in Neon."""
    try:
        print(f"[Worker] Downloading image for {product_id} from {image_url}...")
        image_bytes = fetch_image_bytes(image_url)
        embedding = generate_embedding_from_bytes(image_bytes)
        _index(product_id, embedding, metadata, image_url=image_url)
        print(f"[Worker] Indexed {product_id} from URL {image_url}")
        notify_laravel_callback(product_id, "INDEXED")
    except Exception as e:
        notify_laravel_callback(product_id, "FAILED")
        print(f"[Worker] Failed {product_id} from URL: {e}")
        raise


def _resolve_image_bytes(task: dict) -> tuple[bytes, str | None]:
    """Extract raw image bytes and optional image_url from a task dictionary."""
    product_id = str(task["product_id"])
    image_url = task.get("image_url")
    image_path = task.get("image_path")
    s3_key = task.get("s3_key")
    image_b64 = task.get("image_b64")

    if image_url or (image_path and str(image_path).startswith(("http://", "https://"))):
        url = str(image_url or image_path)
        return fetch_image_bytes(url), url

    if s3_key:
        return sqs_queue.download_s3_bytes(s3_key), None

    if image_b64:
        return base64.b64decode(image_b64), None

    if image_path and os.path.exists(image_path):
        with open(image_path, "rb") as f:
            return f.read(), None

    raise ValueError(f"No valid image source found for product {product_id}")


def process_batch(records: list[dict]) -> dict:
    """
    Process a batch of SQS records with high concurrency:
    1. Parse records
    2. Download image bytes in parallel via ThreadPoolExecutor
    3. Run batched OpenCLIP tensor forward pass
    4. Multi-row batch upsert into Neon pgvector
    5. Notify Laravel callback
    6. Return individual batchItemFailures for any failed record
    """
    failures: list[dict] = []
    parsed_items: list[dict] = []

    for record in records:
        msg_id = record.get("messageId")
        try:
            body = record.get("body") or "{}"
            task = json.loads(body)
            parsed_items.append({"message_id": msg_id, "task": task})
        except Exception as e:
            print(f"[Worker] Failed parsing record {msg_id}: {e}")
            if msg_id:
                failures.append({"itemIdentifier": msg_id})

    if not parsed_items:
        return {"batchItemFailures": failures}

    # Step 1: Concurrently fetch image bytes for all tasks in the batch
    valid_tasks: list[dict] = []

    def _fetch_single(item: dict) -> dict:
        msg_id = item["message_id"]
        task = item["task"]
        product_id = str(task.get("product_id"))
        try:
            image_bytes, url = _resolve_image_bytes(task)
            img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
            return {
                "message_id": msg_id,
                "task": task,
                "product_id": product_id,
                "image": img,
                "image_url": url,
                "success": True,
            }
        except Exception as e:
            print(f"[Worker] Failed fetching image for product {product_id} (msg: {msg_id}): {e}")
            notify_laravel_callback(product_id, "FAILED")
            return {
                "message_id": msg_id,
                "task": task,
                "product_id": product_id,
                "success": False,
                "error": str(e),
            }

    max_workers = min(len(parsed_items), 10)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        results = list(executor.map(_fetch_single, parsed_items))

    for res in results:
        if res["success"]:
            valid_tasks.append(res)
        else:
            if res.get("message_id"):
                failures.append({"itemIdentifier": res["message_id"]})

    # Step 2: Batched PyTorch inference & batch database upsert
    if valid_tasks:
        try:
            images = [t["image"] for t in valid_tasks]
            print(f"[Worker] Running batched CLIP inference on {len(images)} images...")
            embeddings = generate_embeddings_from_images(images)

            db_items = []
            for t, emb in zip(valid_tasks, embeddings):
                db_items.append({
                    "product_id": t["product_id"],
                    "embedding": emb,
                    "metadata": t["task"].get("metadata") or {},
                    "image_url": t["image_url"],
                })

            print(f"[Worker] Upserting batch of {len(db_items)} embeddings to Neon pgvector...")
            upsert_embeddings_batch(db_items)

            # Step 3: Notify Laravel callback in parallel
            def _notify_success(t: dict):
                notify_laravel_callback(t["product_id"], "INDEXED")

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(valid_tasks), 10)) as cb_exec:
                list(cb_exec.map(_notify_success, valid_tasks))

            print(f"[Worker] Batch processing successfully finished for {len(valid_tasks)} products.")
        except Exception as batch_err:
            print(f"[Worker] Error during batch inference or DB upsert: {batch_err}")
            # Mark all valid_tasks in this batch as failed for SQS retry
            for t in valid_tasks:
                if t.get("message_id"):
                    failures.append({"itemIdentifier": t["message_id"]})
                notify_laravel_callback(t["product_id"], "FAILED")

    return {"batchItemFailures": failures}


def process_task(task: dict):
    """
    Process one SQS task payload.

    Supported sources (priority):
    - image_url / http image_path
    - s3_key (+ S3_BUCKET)
    - image_b64 (small payloads)
    - local image_path
    """
    product_id = str(task["product_id"])
    metadata = task.get("metadata") or {}
    image_url = task.get("image_url")
    image_path = task.get("image_path")
    s3_key = task.get("s3_key")
    image_b64 = task.get("image_b64")

    if image_url or (image_path and str(image_path).startswith(("http://", "https://"))):
        url = image_url or image_path
        process_from_url(product_id, url, metadata)
        return

    if s3_key:
        image_bytes = sqs_queue.download_s3_bytes(s3_key)
        process_from_bytes(product_id, image_bytes, metadata)
        return

    if image_b64:
        image_bytes = base64.b64decode(image_b64)
        process_from_bytes(product_id, image_bytes, metadata)
        return

    if image_path and os.path.exists(image_path):
        process_from_path(product_id, image_path, metadata)
        return

    raise ValueError(f"No valid image source for product {product_id}")


def retry_pending_tasks():
    """
    Local file-queue recovery stub.

    On Lambda, SQS / DLQ handles retries — no startup redrive needed.
    """
    if sqs_queue.is_sqs_enabled():
        print("[Recovery] SQS enabled — skipping local file-queue recovery")
        return
    print("[Recovery] No local pending-task recovery on Neon/SQS stack")
