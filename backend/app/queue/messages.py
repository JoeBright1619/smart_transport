"""Queue message schemas.

These are the wire formats for messages that cross the RabbitMQ boundary
between the MQTT subscribers (producers) and the worker processes
(consumers). They are *not* HTTP response models — they deliberately use
snake_case (plain ``BaseModel``), not the camelCase ``APIModel`` used by
the REST layer, to keep the internal wire format stable regardless of API
conventions.

Both wrappers reject extra fields (``extra="forbid"``) so a buggy producer
fails loudly at publish time rather than silently shipping a malformed
message into the queue.
"""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.schemas.gps import GPSPositionUpdate
from app.schemas.occupancy import OccupancyEvent


class PositionMessage(BaseModel):
    """Envelope for a GPS position update travelling through RabbitMQ."""

    model_config = ConfigDict(extra="forbid")

    position: GPSPositionUpdate = Field(
        description="The validated GPS position payload.",
    )
    correlation_id: str = Field(
        min_length=1,
        description=(
            "Producer-generated ID used to trace this message through the "
            "queue, worker logs, and (later) the DLQ."
        ),
    )
    enqueued_at: AwareDatetime = Field(
        description="UTC timestamp when the producer enqueued the message.",
    )


class OccupancyMessage(BaseModel):
    """Envelope for an occupancy event travelling through RabbitMQ."""

    model_config = ConfigDict(extra="forbid")

    event: OccupancyEvent = Field(
        description="The validated occupancy event payload.",
    )
    correlation_id: str = Field(
        min_length=1,
        description=(
            "Producer-generated ID used to trace this message through the "
            "queue, worker logs, and (later) the DLQ."
        ),
    )
    enqueued_at: AwareDatetime = Field(
        description="UTC timestamp when the producer enqueued the message.",
    )
