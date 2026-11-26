"""Unit tests for scripts/inspect_dlq.

Mocks the aio_pika channel/queue/message so no broker is required. The
integration test that drives a real broker lives in Task 4.4.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import aio_pika
import pytest

from app.queue.messages import DLQEnvelope
from scripts import inspect_dlq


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


class _FakeMessage:
    def __init__(self, body: bytes, headers: dict | None = None) -> None:
        self.body = body
        self.headers = headers or {}
        self.acked = False

    async def ack(self) -> None:
        self.acked = True


class _FakeQueue:
    def __init__(self, messages: list[_FakeMessage]) -> None:
        self._messages = list(messages)
        self.name = "fake-queue"

    async def get(self, no_ack: bool = False) -> _FakeMessage:
        if not self._messages:
            raise aio_pika.exceptions.QueueEmpty()
        return self._messages.pop(0)


class _FakeExchange:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish(self, message: Any, routing_key: str, **kwargs) -> None:
        self.published.append(
            {
                "body": message.body,
                "headers": dict(message.headers or {}),
                "routing_key": routing_key,
            }
        )


class _FakeChannel:
    def __init__(self, queues: dict[str, _FakeQueue]) -> None:
        self._queues = queues
        self.default_exchange = _FakeExchange()

    async def declare_queue(
        self, name: str, durable: bool = False, passive: bool = False
    ) -> _FakeQueue:
        if name not in self._queues:
            if passive:
                raise aio_pika.exceptions.ChannelClosed(404, "NOT_FOUND")
            self._queues[name] = _FakeQueue([])
        return self._queues[name]


def _channel(messages: list[_FakeMessage]) -> _FakeChannel:
    return _FakeChannel({"positions.dlq": _FakeQueue(messages)})


class TestListMessages:
    async def test_list_empty_dlq_returns_zero(self):
        channel = _channel([])
        assert (
            await inspect_dlq._list_messages(channel, "positions.dlq", as_json=False)
            == 0
        )

    async def test_list_republishes_each_message(self, capsys):
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-1"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-2"})),
        ]
        channel = _channel(msgs)
        count = await inspect_dlq._list_messages(
            channel, "positions.dlq", as_json=False
        )
        assert count == 2
        # Each message: one republish to the DLQ + ACK.
        assert len(channel.default_exchange.published) == 2
        for p in channel.default_exchange.published:
            assert p["routing_key"] == "positions.dlq"
        for m in msgs:
            assert m.acked is True
        out = capsys.readouterr().out
        assert "#1" in out and "#2" in out
        assert "RuntimeError" in out and "boom" in out

    async def test_list_json_mode(self, capsys):
        msgs = [_FakeMessage(_envelope_json())]
        channel = _channel(msgs)
        count = await inspect_dlq._list_messages(channel, "positions.dlq", as_json=True)
        assert count == 1
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed[0]["envelope"]["error_type"] == "RuntimeError"
        assert parsed[0]["index"] == 1

    async def test_list_missing_dlq_raises(self):
        channel = _FakeChannel({})  # no positions.dlq
        with pytest.raises(aio_pika.exceptions.ChannelClosed):
            await inspect_dlq._list_messages(channel, "positions.dlq", as_json=False)


class TestReplayMessage:
    async def test_replay_target_moves_to_main_and_removes_from_dlq(self, capsys):
        msgs = [
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-1"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-2"})),
            _FakeMessage(_envelope_json(original={"vehicle_id": "veh-3"})),
        ]
        channel = _channel(msgs)
        found = await inspect_dlq._replay_message(
            channel, "positions.dlq", "positions", target_index=2
        )
        assert found is True
        # veh-1 and veh-3 republished back to DLQ; veh-2 republished to positions.
        assert len(channel.default_exchange.published) == 3
        routing_keys = [p["routing_key"] for p in channel.default_exchange.published]
        assert routing_keys.count("positions") == 1
        assert routing_keys.count("positions.dlq") == 2
        # The one republished to positions is veh-2.
        veh2 = [
            p
            for p in channel.default_exchange.published
            if p["routing_key"] == "positions"
        ][0]
        assert json.loads(veh2["body"])["vehicle_id"] == "veh-2"
        # All acked.
        for m in msgs:
            assert m.acked is True
        assert "Replayed #2" in capsys.readouterr().out

    async def test_replay_strips_retry_count_header(self):
        msgs = [
            _FakeMessage(
                _envelope_json(original={"vehicle_id": "veh-1"}),
                headers={"x-retry-count": 3, "x-trace-id": "keep-me"},
            )
        ]
        channel = _channel(msgs)
        await inspect_dlq._replay_message(
            channel, "positions.dlq", "positions", target_index=1
        )
        published = channel.default_exchange.published[0]
        assert published["routing_key"] == "positions"
        assert "x-retry-count" not in published["headers"]
        assert published["headers"]["x-trace-id"] == "keep-me"

    async def test_replay_index_out_of_range_returns_false(self):
        msgs = [_FakeMessage(_envelope_json())]
        channel = _channel(msgs)
        found = await inspect_dlq._replay_message(
            channel, "positions.dlq", "positions", target_index=5
        )
        assert found is False
        # The single message should be republished back to the DLQ.
        assert len(channel.default_exchange.published) == 1
        assert channel.default_exchange.published[0]["routing_key"] == "positions.dlq"


class TestMain:
    async def test_main_list_missing_dlq_exits_zero(self, monkeypatch, capsys):
        """A nonexistent DLQ prints a message and exits 0 for list mode."""

        async def fake_connect(_url: str) -> Any:
            class _Conn:
                async def channel(self) -> _FakeChannel:
                    return _FakeChannel({})

                async def close(self) -> None:
                    pass

            return _Conn()

        monkeypatch.setattr(inspect_dlq.aio_pika, "connect_robust", fake_connect)
        exit_code = await inspect_dlq.main("positions", replay=None, as_json=False)
        assert exit_code == 0
        err = capsys.readouterr().err
        assert "does not exist" in err

    async def test_main_replay_out_of_range_exits_nonzero(self, monkeypatch, capsys):
        async def fake_connect(_url: str) -> Any:
            class _Conn:
                async def channel(self) -> _FakeChannel:
                    return _FakeChannel({"positions.dlq": _FakeQueue([])})

                async def close(self) -> None:
                    pass

            return _Conn()

        monkeypatch.setattr(inspect_dlq.aio_pika, "connect_robust", fake_connect)
        exit_code = await inspect_dlq.main("positions", replay=1, as_json=False)
        assert exit_code == 1
        assert "not found" in capsys.readouterr().err
