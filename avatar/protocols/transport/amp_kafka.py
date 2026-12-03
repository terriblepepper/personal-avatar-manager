"""One lazy, acknowledged AMP Kafka connection per application."""
import asyncio
import json
from time import monotonic

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError
from wit.acps.amp.store import BaseAmpStore


class AmpKafka:
    def __init__(self, brokers):
        self.brokers = brokers
        self.producer = None
        self.connected = False
        self.lock = asyncio.Lock()
        self.retry_at = 0.

    async def _connection(self):
        async with self.lock:
            if self.producer is None:
                if monotonic() < self.retry_at:
                    raise ConnectionError('AMP Kafka reconnect pending')
                producer = AIOKafkaProducer(bootstrap_servers=list(self.brokers),
                                            enable_idempotence=True, request_timeout_ms=10000)
                try:
                    await producer.start()
                except BaseException:
                    self.retry_at = monotonic() + 1
                    await producer.stop()
                    raise
                self.producer = producer
            return self.producer

    async def publish(self, topic, aic, payload):
        if not self.brokers:
            return
        producer = await self._connection()
        try:
            await producer.send_and_wait(topic, payload, key=aic.encode())
        except (KafkaError, RuntimeError) as exc:
            if self.producer is producer:
                self.connected = False
                # aiokafka reconnects retriable failures on the same producer.
                if not getattr(exc, 'retriable', False):
                    self.producer = None
                    self.retry_at = monotonic() + 1
                    await producer.stop()
            raise
        except asyncio.CancelledError:
            if self.producer is producer:
                self.connected = False
            raise
        else:
            if self.producer is producer:
                self.connected = True

    async def close(self):
        if self.producer is not None:
            await self.producer.stop()
        self.producer = None
        self.connected = False


class PublishedAmpStore(BaseAmpStore):
    def __init__(self, local, kafka):
        self.local, self.kafka = local, kafka

    async def open(self):
        await self.local.open()

    async def append(self, record):
        await self.local.append(record)
        payload = json.dumps(record.to_document(), ensure_ascii=False,
                             allow_nan=False, separators=(',', ':')).encode()
        async with asyncio.timeout(10):
            await self.kafka.publish('amp.' + record.log_type.value, record.aic, payload)

    async def close(self):
        await self.local.close()
