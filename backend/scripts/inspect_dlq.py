"""Inspect and replay messages from a dead-letter queue.

Usage (from the repo root, inside the backend container or a venv with
``aio-pika`` installed):

    python -m scripts.inspect_dlq positions
    python -m scripts.inspect_dlq positions --replay 2
    python -m scripts.inspect_dlq occupancy --json

Without ``--replay``, lists every message in ``{queue}.dlq`` and puts each
one back (peek, no reprocessing). With ``--replay N``, moves the Nth
message (1-based, current queue order) back to the main ``{queue}`` and
removes it from the DLQ. ``x-retry-count`` is stripped on replay so the
message gets a fresh retry budget.

The list operation is not side-effect-free at the broker level: RabbitMQ has
no native "read without consuming", so each message is fetched, displayed,
With nack-requeue, RabbitMQ puts messages back at their original position, so order is preserved.
The worker is unaffected — it consumes from ``{queue}``, not ``{queue}.dlq``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any

import aio_pika
from aio_pika import DeliveryMode, Message

from app.core.config import settings
from app.queue.messages import DLQEnvelope

logger = logging.getLogger(__name__)

QUEUES = ("positions", "occupancy")


def _dlq_name(queue: str) -> str:
    return f"{queue}.dlq"


def _print_message(index: int, envelope: DLQEnvelope) -> None:
    """Human-readable one-message block."""
    original = envelope.original
    # Best-effort identifier for the original: positions carry correlation_id
    # at the top level; occupancy carries idempotency_key inside `event`.
    hint = ""
    if isinstance(original, dict):
        if "correlation_id" in original:
            hint = f"correlation_id={original['correlation_id']}"
        elif isinstance(original.get("event"), dict):
            hint = f"idempotency_key={original['event'].get('idempotency_key', '?')}"
        elif "vehicle_id" in original:
            hint = f"vehicle_id={original['vehicle_id']}"
    if hint:
        hint = f"  {hint}"

    print(
        f"  #{index}  {envelope.failed_at.isoformat()}  "
        f"attempts={envelope.attempts}  "
        f"{envelope.error_type}: {envelope.error_message}"
    )
    if hint:
        print(f"      original:{hint}")


async def _list_messages(channel: Any, queue_name: str, *, as_json: bool) -> int:
    """List every DLQ message without consuming it. Returns count.

    Messages are fetched unacked and nack-requeued at the end, so they return
    to their original positions. If the process dies midway, the broker
    requeues them automatically.
    """
    dlq = await channel.declare_queue(queue_name, durable=True, passive=True)
    n = dlq.declaration_result.message_count  # bound the loop
    fetched: list[Any] = []
    collected: list[dict[str, Any]] = []
    try:
        for _ in range(n):
            msg = await dlq.get(no_ack=False, fail=False)  # None if empty
            if msg is None:
                break
            fetched.append(msg)
            index = len(fetched)
            envelope = DLQEnvelope.model_validate_json(msg.body)
            if as_json:
                collected.append(
                    {"index": index, "envelope": envelope.model_dump(mode="json")}
                )
            else:
                _print_message(index, envelope)
    finally:
        for msg in fetched:
            await msg.nack(requeue=True)

    if as_json:
        print(json.dumps(collected, indent=2))
    return len(fetched)


async def _replay_message(
    channel: Any, dlq_name: str, main_name: str, target_index: int
) -> bool:
    dlq = await channel.declare_queue(dlq_name, durable=True, passive=True)
    main_queue = await channel.declare_queue(main_name, durable=True)
    n = dlq.declaration_result.message_count
    if not 1 <= target_index <= n:
        return False

    skipped: list[Any] = []
    replayed = False
    try:
        for index in range(1, target_index + 1):  # stop once the target is reached
            msg = await dlq.get(no_ack=False, fail=False)
            if msg is None:
                break
            if index != target_index:
                skipped.append(msg)
                continue

            envelope = DLQEnvelope.model_validate_json(msg.body)
            headers = dict(msg.headers or {})
            headers.pop("x-retry-count", None)
            await channel.default_exchange.publish(
                Message(
                    body=json.dumps(envelope.original).encode("utf-8"),
                    headers=headers,
                    delivery_mode=DeliveryMode.PERSISTENT,
                    content_type="application/json",
                ),
                routing_key=main_name,
            )
            await msg.ack()
            print(
                f"Replayed #{index} to {main_queue.name} "
                f"(original error: {envelope.error_type}: {envelope.error_message}). "
                "Removed from DLQ."
            )
            replayed = True
    finally:
        for msg in skipped:
            await msg.nack(requeue=True)
    return replayed


async def main(queue: str, replay: int | None, as_json: bool) -> int:
    """Run the inspector. Returns process exit code."""
    queue_name = _dlq_name(queue)
    connection = await aio_pika.connect_robust(settings.RABBITMQ_URL)
    try:
        channel = await connection.channel()
        try:
            if replay is None:
                if not as_json:
                    print(f"DLQ: {queue_name}")
                count = await _list_messages(channel, queue_name, as_json=as_json)
                if count == 0 and not as_json:
                    print("  (empty)")
                return 0
            found = await _replay_message(channel, queue_name, queue, replay)
            if not found:
                print(
                    f"Replay target #{replay} not found — DLQ {queue_name} "
                    "has fewer messages.",
                    file=sys.stderr,
                )
                return 1
            return 0
        except aio_pika.exceptions.ChannelClosed:
            print(
                f"DLQ {queue_name} does not exist (no messages have been "
                "dead-lettered yet).",
                file=sys.stderr,
            )
            return 0 if replay is None else 1
    finally:
        await connection.close()


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("queue", choices=QUEUES, help="main queue name (not the DLQ name)")
    p.add_argument(
        "--replay",
        type=int,
        default=None,
        metavar="INDEX",
        help=(
            "Replay the INDEX-th (1-based, current queue order) message to "
            "the main queue and remove it from the DLQ. Without this flag, "
            "the DLQ is listed (peek only)."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the listing as JSON (ignored with --replay).",
    )
    return p.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)-5s %(message)s")
    args = _parse_args()
    sys.exit(asyncio.run(main(args.queue, args.replay, args.json)))
