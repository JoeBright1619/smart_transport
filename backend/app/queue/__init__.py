"""Queue abstraction layer: message schemas, producer/consumer interfaces, RabbitMQ impl."""

from app.queue.rabbitmq import RabbitMQConsumer, RabbitMQProducer

# Module-level singleton — zero import-time I/O. ``publish`` connects lazily,
# so importing this module from a test or a script that never publishes does
# not touch the network. Shutdown wiring lives in ``main.lifespan``.
queue_producer = RabbitMQProducer()

__all__ = ["RabbitMQConsumer", "RabbitMQProducer", "queue_producer"]
