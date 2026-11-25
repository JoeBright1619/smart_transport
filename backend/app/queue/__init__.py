"""Queue abstraction layer: message schemas, producer/consumer interfaces, RabbitMQ impl."""

from app.queue.messages import DLQEnvelope
from app.queue.rabbitmq import RabbitMQConsumer, RabbitMQProducer

queue_producer = RabbitMQProducer()

__all__ = ["DLQEnvelope", "RabbitMQConsumer", "RabbitMQProducer", "queue_producer"]
