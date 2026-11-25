"""Tests for queue message schemas (PositionMessage, OccupancyMessage)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.queue.messages import DLQEnvelope, OccupancyMessage, PositionMessage
from app.schemas.gps import GPSPositionUpdate
from app.schemas.occupancy import OccupancyEvent


def _valid_position_data() -> dict:
    return {
        "vehicle_id": "veh-123",
        "tenant_id": "tenant-1",
        "lat": -1.9536,
        "lng": 30.0606,
        "speed": 45,
        "heading": 90,
        "fuel": 85,
        "engine_status": "good",
        "timestamp": "2026-09-24T09:00:00Z",
    }


def _valid_occupancy_data() -> dict:
    return {
        "vehicle_id": "veh-123",
        "tenant_id": "tenant-1",
        "stop_id": "stop-1",
        "route_id": "route-1",
        "onboard": 10,
        "boardings": 2,
        "alightings": 1,
        "arrival_sequence": 3,
        "position_timestamp": "2026-09-24T09:00:00Z",
        "service_timestamp": "2026-09-24T09:00:01Z",
        "idempotency_key": "occ-1",
    }


def _valid_position_message_data() -> dict:
    return {
        "position": GPSPositionUpdate(**_valid_position_data()),
        "correlation_id": "corr-1",
        "enqueued_at": datetime(2026, 9, 24, 9, 0, 1, tzinfo=timezone.utc),
    }


def _valid_occupancy_message_data() -> dict:
    return {
        "event": OccupancyEvent(**_valid_occupancy_data()),
        "correlation_id": "corr-2",
        "enqueued_at": datetime(2026, 9, 24, 9, 0, 1, tzinfo=timezone.utc),
    }


class TestPositionMessage:
    """Tests for the PositionMessage envelope."""

    def test_valid_payload(self):
        """A well-formed position envelope validates."""
        msg = PositionMessage(**_valid_position_message_data())
        assert msg.position.vehicle_id == "veh-123"
        assert msg.correlation_id == "corr-1"
        assert msg.enqueued_at.tzinfo is not None

    def test_missing_position(self):
        """Missing inner position fails."""
        data = _valid_position_message_data()
        del data["position"]
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_missing_correlation_id(self):
        """Missing correlation_id fails."""
        data = _valid_position_message_data()
        del data["correlation_id"]
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_empty_correlation_id(self):
        """Empty correlation_id fails the min_length=1 constraint."""
        data = _valid_position_message_data()
        data["correlation_id"] = ""
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_missing_enqueued_at(self):
        """Missing enqueued_at fails."""
        data = _valid_position_message_data()
        del data["enqueued_at"]
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_naive_enqueued_at(self):
        """Naive datetime fails — queue timestamps must carry a timezone."""
        data = _valid_position_message_data()
        data["enqueued_at"] = datetime(2026, 9, 24, 9, 0, 0)  # no tzinfo
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_extra_field_forbidden(self):
        """extra="forbid" rejects unknown wrapper fields.

        Asserts ValidationError specifically (not bare Exception) because the
        point of the test is that the *schema* rejects the field — a TypeError
        from a typo in the test itself should not pass this.
        """
        data = _valid_position_message_data()
        data["unexpected"] = "x"
        with pytest.raises(ValidationError):
            PositionMessage(**data)

    def test_invalid_inner_position(self):
        """Inner GPSPositionUpdate validation still runs — a payload missing
        required GPS fields fails at the envelope level too."""
        data = _valid_position_message_data()
        data["position"] = {"vehicle_id": "veh-123"}  # missing required fields
        with pytest.raises(Exception):
            PositionMessage(**data)

    def test_json_round_trip(self):
        """Serializing to JSON and back preserves all fields."""
        original = PositionMessage(**_valid_position_message_data())
        restored = PositionMessage.model_validate_json(original.model_dump_json())
        assert restored.model_dump() == original.model_dump()

    def test_dump_is_snake_case(self):
        """Wire format is snake_case even though GPSPositionUpdate inherits
        the camelCase APIModel — model_dump() without by_alias=True keeps
        snake_case at both levels."""
        dumped = PositionMessage(**_valid_position_message_data()).model_dump()
        assert "correlation_id" in dumped
        assert "enqueued_at" in dumped
        assert "correlationId" not in dumped
        assert "vehicle_id" in dumped["position"]
        assert "vehicleId" not in dumped["position"]


class TestOccupancyMessage:
    """Tests for the OccupancyMessage envelope."""

    def test_valid_payload(self):
        """A well-formed occupancy envelope validates."""
        msg = OccupancyMessage(**_valid_occupancy_message_data())
        assert msg.event.vehicle_id == "veh-123"
        assert msg.correlation_id == "corr-2"
        assert msg.enqueued_at.tzinfo is not None

    def test_missing_event(self):
        """Missing inner event fails."""
        data = _valid_occupancy_message_data()
        del data["event"]
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_missing_correlation_id(self):
        """Missing correlation_id fails."""
        data = _valid_occupancy_message_data()
        del data["correlation_id"]
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_empty_correlation_id(self):
        """Empty correlation_id fails the min_length=1 constraint."""
        data = _valid_occupancy_message_data()
        data["correlation_id"] = ""
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_missing_enqueued_at(self):
        """Missing enqueued_at fails."""
        data = _valid_occupancy_message_data()
        del data["enqueued_at"]
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_naive_enqueued_at(self):
        """Naive datetime fails — queue timestamps must carry a timezone."""
        data = _valid_occupancy_message_data()
        data["enqueued_at"] = datetime(2026, 9, 24, 9, 0, 0)  # no tzinfo
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_extra_field_forbidden(self):
        """extra="forbid" rejects unknown wrapper fields."""
        data = _valid_occupancy_message_data()
        data["unexpected"] = "x"
        with pytest.raises(ValidationError):
            OccupancyMessage(**data)

    def test_invalid_inner_event(self):
        """Inner OccupancyEvent validation still runs."""
        data = _valid_occupancy_message_data()
        data["event"] = {"vehicle_id": "veh-123"}  # missing required fields
        with pytest.raises(Exception):
            OccupancyMessage(**data)

    def test_json_round_trip(self):
        """Serializing to JSON and back preserves all fields."""
        original = OccupancyMessage(**_valid_occupancy_message_data())
        restored = OccupancyMessage.model_validate_json(original.model_dump_json())
        assert restored.model_dump() == original.model_dump()

    def test_dump_is_snake_case(self):
        """Wire format is snake_case."""
        dumped = OccupancyMessage(**_valid_occupancy_message_data()).model_dump()
        assert "correlation_id" in dumped
        assert "correlationId" not in dumped
        assert "vehicle_id" in dumped["event"]
        assert "vehicleId" not in dumped["event"]

    def test_inner_occupancy_extra_ignored(self):
        """OccupancyEvent sets extra="ignore" — unknown inner fields are
        dropped, not rejected. The wrapper's extra="forbid" only applies at
        the wrapper level. This is a deliberate asymmetry: the occupancy wire
        format is owned by passenger_service and may evolve forward-
        compatibly."""
        msg = OccupancyMessage(**_valid_occupancy_message_data())
        dumped = msg.model_dump()
        dumped["event"]["future_field"] = "ignored"
        restored = OccupancyMessage.model_validate(dumped)
        assert not hasattr(restored.event, "future_field")


class TestDLQEnvelope:
    """Tests for the dead-letter envelope."""

    def _valid_envelope_data(self) -> dict:
        return {
            "original": {"vehicle_id": "veh-123", "speed": 45},
            "error_type": "RuntimeError",
            "error_message": "db down",
            "attempts": 3,
            "queue": "positions",
            "failed_at": datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
        }

    def test_valid_envelope(self):
        env = DLQEnvelope(**self._valid_envelope_data())
        assert env.original["vehicle_id"] == "veh-123"
        assert env.error_type == "RuntimeError"
        assert env.attempts == 3
        assert env.queue == "positions"
        assert env.failed_at.tzinfo is not None

    def test_missing_original_fails(self):
        data = self._valid_envelope_data()
        del data["original"]
        with pytest.raises(Exception):
            DLQEnvelope(**data)

    def test_missing_error_type_fails(self):
        data = self._valid_envelope_data()
        del data["error_type"]
        with pytest.raises(Exception):
            DLQEnvelope(**data)

    def test_empty_error_type_fails(self):
        data = self._valid_envelope_data()
        data["error_type"] = ""
        with pytest.raises(Exception):
            DLQEnvelope(**data)

    def test_attempts_must_be_positive(self):
        data = self._valid_envelope_data()
        data["attempts"] = 0
        with pytest.raises(Exception):
            DLQEnvelope(**data)

    def test_naive_failed_at_fails(self):
        data = self._valid_envelope_data()
        data["failed_at"] = datetime(2026, 11, 24, 12, 0)  # no tzinfo
        with pytest.raises(Exception):
            DLQEnvelope(**data)

    def test_extra_field_forbidden(self):
        data = self._valid_envelope_data()
        data["unexpected"] = "x"
        with pytest.raises(ValidationError):
            DLQEnvelope(**data)

    def test_json_round_trip(self):
        original = DLQEnvelope(**self._valid_envelope_data())
        restored = DLQEnvelope.model_validate_json(original.model_dump_json())
        assert restored.model_dump() == original.model_dump()
