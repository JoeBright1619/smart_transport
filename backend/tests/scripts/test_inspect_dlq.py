"""Unit tests for scripts/inspect_dlq.

Mocks the aio_pika channel/queue/message so no broker is required. The
integration test that drives a real broker lives in
tests/queue/test_dlq_integration.py.

The fakes model the aio_pika API shape the inspector touches:
- channel.declare_queue(name, durable=True, passive=True) -> _FakeQueue,
  raising ChannelClosed if passive and missing.
- queue.declaration_result.message_count
- queue.name
- queue.get(no_ack=False, fail=False) -> _FakeMessage | None
- message.body, message.headers, message.ack(), message.nack(requeue)
- channel.default_exchange.publish(message, routing_key=...) -> captured

The fake queue's ``get`` pops from a list and decrements ``message_count``,
mirroring the real broker. The inspector's bounded loop (``for _ in
range(message_count)``) depends on this. A regression that reintroduced
the old republish-then-loop behavior would refill the list via ``publish``
and hang — this test file would catch it because each test runs inside
``asyncio.wait_for(..., timeout=2)``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import aio_pika
import pytest

from app.queue.messages import DLQEnvelope
from scripts import inspect_dlq

_TIMEOUT = 2.0  # cap each test so a regression that hangs fails instead of stalling


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeMessage:
    def __init__(self, body: bytes, headers: dict | None = None) -> None:
        self.body = body
        self.headers = headers or {}
        self.acked = False
        self.nacked: list[bool] = []

    async def ack(self) -> None:
        self.acked = True

    async def nack(self, requeue: bool) -> None:
        self.nacked.append(requeue)


class _FakeDeclarationResult:
    def __init__(self, message_count: int) -> None:
        self.message_count = message_count


class _FakeQueue:
    def __init__(self, name: str, messages: list[_FakeMessage]) -> None:
        self.name = name
        self._messages = list(messages)
        self.declaration_result = _FakeDeclarationResult(len(messages))

    async def get(
        self, *, no_ack: bool = False, fail: bool = True
    ) -> _FakeMessage | None:
        if not self._messages:
            if fail:
                raise aio_pika.exceptions.QueueEmpty()
            return None
        msg = self._messages.pop(0)
        self.declaration_result.message_count = len(self._messages)
        return msg


class _FakeExchange:
    def __init__(self, queues: dict[str, _FakeQueue]) -> None:
        self._queues = queues
        self.published: list[dict[str, Any]] = []

    async def publish(self, message: Any, routing_key: str, **kwargs: Any) -> None:
        self.published.append(
            {
                "body": message.body,
                "headers": dict(message.headers or {}),
                "routing_key": routing_key,
            }
        )
        # If the inspector ever regresses to republish-then-loop, the
        # republished message appears back in the target queue and the
        # test hangs — caught by asyncio.wait_for below.
        q = self._queues.get(routing_key)
        if q is not None:
            q._messages.append(_FakeMessage(message.body, dict(message.headers or {})))
            q.declaration_result.message_count = len(q._messages)


class _FakeChannel:
    def __init__(self, queues: dict[str, _FakeQueue]) -> None:
        self._queues = queues
        self.default_exchange = _FakeExchange(queues)

    async def declare_queue(
        self, name: str, durable: bool = False, passive: bool = False
    ) -> _FakeQueue:
        if name not in self._queues:
            if passive:
                raise aio_pika.exceptions.ChannelClosed(404, "NOT_FOUND")
            self._queues[name] = _FakeQueue(name, [])
        return self._queues[name]


def _envelope_json(
    *,
    original: dict | None = None,
    error_type: str = "RuntimeError",
    error_message: str = "boom",
    attempts: int = 3,
    queue: str = "positions",
) -> bytes:
    env = DLQEnvelope(
        original=original or {"correlation_id": "corr-1", "vehicle_id": "veh-1"},
        error_type=error_type,
        error_message=error_message,
        attempts=attempts,
        queue=queue,
        failed_at=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc),
    )
    return env.model_dump_json().encode("utf-8")


def _channel(
    messages: list[_FakeMessage], *, dlq_name: str = "positions.dlq"
) -> _FakeChannel:
    return _FakeChannel({dlq_name: _FakeQueue(dlq_name, messages)})


# ---------------------------------------------------------------------------
# _list_messages
# ---------------------------------------------------------------------------


class TestListMessages:
    async def test_list_empty_dlq_returns_zero(self):
        channel = _channel([])
        count = await asyncio.wait_for(
            inspect_dlq._list_messages(channel, "positions.dlq", as_json=False),
            timeout=_TIMEOUT,
        )
        assert count == 0

    async def test_list_reads_all_and_nacks_without_republish(self, capsys):
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-1"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-2"})),
        ]
        channel = _channel(msgs)
        count = await asyncio.wait_for(
            inspect_dlq._list_messages(channel, "positions.dlq", as_json=False),
            timeout=_TIMEOUT,
        )
        assert count == 2
        # No republish during listing.
        assert channel.default_exchange.published == []
        # Every message was nacked with requeue=True.
        for m in msgs:
            assert m.nacked == [True]
            assert m.acked is False
        out = capsys.readouterr().out
        assert "#1" in out and "#2" in out
        assert "RuntimeError" in out and "boom" in out

    async def test_list_json_mode(self, capsys):
        msgs = [_FakeMessage(_envelope_json())]
        channel = _channel(msgs)
        count = await asyncio.wait_for(
            inspect_dlq._list_messages(channel, "positions.dlq", as_json=True),
            timeout=_TIMEOUT,
        )
        assert count == 1
        parsed = json.loads(capsys.readouterr().out)
        assert parsed[0]["envelope"]["error_type"] == "RuntimeError"
        assert parsed[0]["index"] == 1

    async def test_list_missing_dlq_raises(self):
        channel = _FakeChannel({})
        with pytest.raises(aio_pika.exceptions.ChannelClosed):
            await asyncio.wait_for(
                inspect_dlq._list_messages(channel, "positions.dlq", as_json=False),
                timeout=_TIMEOUT,
            )

    async def test_list_bounds_loop_at_message_count(self):
        """Regression guard: the old code looped until QueueEmpty and
        republished each message, so the queue never emptied. The fixed
        code bounds the loop with message_count. With a fake that models
        republish-as-refill, this test hangs under the old code and
        completes under the new."""
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": f"veh-{i}"}))
            for i in range(3)
        ]
        channel = _channel(msgs)
        count = await asyncio.wait_for(
            inspect_dlq._list_messages(channel, "positions.dlq", as_json=False),
            timeout=_TIMEOUT,
        )
        assert count == 3

    async def test_list_nacks_even_on_malformed_message(self):
        """A malformed envelope in the middle still results in nack of
        everything fetched — nothing is lost."""
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-1"})),
            _FakeMessage(b"not-json"),  # will raise DLQEnvelope validation
        ]
        channel = _channel(msgs)
        with pytest.raises(Exception):  # ValidationError or JSONDecodeError
            await asyncio.wait_for(
                inspect_dlq._list_messages(channel, "positions.dlq", as_json=False),
                timeout=_TIMEOUT,
            )
        # The first message was fetched and must have been nacked in finally.
        assert msgs[0].nacked == [True]


# ---------------------------------------------------------------------------
# _replay_message
# ---------------------------------------------------------------------------


class TestReplayMessage:
    async def test_replay_target_publishes_to_main_and_acks(self, capsys):
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-1"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-2"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-3"})),
        ]
        channel = _channel(msgs)
        found = await asyncio.wait_for(
            inspect_dlq._replay_message(channel, "positions.dlq", "positions", 2),
            timeout=_TIMEOUT,
        )
        assert found is True
        # One publish: the target, to "positions".
        assert len(channel.default_exchange.published) == 1
        pub = channel.default_exchange.published[0]
        assert pub["routing_key"] == "positions"
        assert json.loads(pub["body"]) == {"vehicle_id": "veh-2"}
        # Target acked; skipped nacked; nothing else acked.
        assert msgs[1].acked is True
        assert msgs[0].nacked == [True]
        assert msgs[2].nacked == []  # never fetched (loop stopped at target)
        out = capsys.readouterr().out
        assert "Replayed #2" in out

    async def test_replay_strips_retry_count_preserves_other_headers(self):
        msgs = [
            _FakeMessage(
                _envelope_json(original={"vehicle_id": "veh-1"}),
                headers={"x-retry-count": 3, "x-trace-id": "keep-me"},
            )
        ]
        channel = _channel(msgs)
        await asyncio.wait_for(
            inspect_dlq._replay_message(channel, "positions.dlq", "positions", 1),
            timeout=_TIMEOUT,
        )
        pub = channel.default_exchange.published[0]
        assert "x-retry-count" not in pub["headers"]
        assert pub["headers"]["x-trace-id"] == "keep-me"

    async def test_replay_index_out_of_range_returns_false_without_fetching(self):
        msgs = [_FakeMessage(_envelope_json())]
        channel = _channel(msgs)
        found = await asyncio.wait_for(
            inspect_dlq._replay_message(channel, "positions.dlq", "positions", 5),
            timeout=_TIMEOUT,
        )
        assert found is False
        # No message fetched, no publish, no ack/nack.
        assert channel.default_exchange.published == []
        assert msgs[0].acked is False
        assert msgs[0].nacked == []

    async def test_replay_index_zero_returns_false(self):
        msgs = [_FakeMessage(_envelope_json())]
        channel = _channel(msgs)
        found = await asyncio.wait_for(
            inspect_dlq._replay_message(channel, "positions.dlq", "positions", 0),
            timeout=_TIMEOUT,
        )
        assert found is False
        assert msgs[0].acked is False
        assert msgs[0].nacked == []


# ---------------------------------------------------------------------------
# main() — the missing-DLQ path
# ---------------------------------------------------------------------------


class TestMain:
    async def test_main_list_missing_dlq_exits_zero(self, monkeypatch, capsys):
        async def fake_connect(_url: str) -> Any:
            class _Conn:
                async def channel(self) -> _FakeChannel:
                    return _FakeChannel({})

                async def close(self) -> None:
                    pass

            return _Conn()

        monkeypatch.setattr(inspect_dlq.aio_pika, "connect_robust", fake_connect)
        exit_code = await asyncio.wait_for(
            inspect_dlq.main("positions", replay=None, as_json=False),
            timeout=_TIMEOUT,
        )
        assert exit_code == 0
        assert "does not exist" in capsys.readouterr().err

    async def test_main_replay_out_of_range_exits_nonzero(self, monkeypatch, capsys):
        async def fake_connect(_url: str) -> Any:
            class _Conn:
                async def channel(self) -> _FakeChannel:
                    return _FakeChannel(
                        {"positions.dlq": _FakeQueue("positions.dlq", [])}
                    )

                async def close(self) -> None:
                    pass

            return _Conn()

        monkeypatch.setattr(inspect_dlq.aio_pika, "connect_robust", fake_connect)
        exit_code = await asyncio.wait_for(
            inspect_dlq.main("positions", replay=1, as_json=False),
            timeout=_TIMEOUT,
        )
        assert exit_code == 1
        assert "not found" in capsys.readouterr().err
