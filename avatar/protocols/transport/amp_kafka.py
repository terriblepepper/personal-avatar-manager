"""One lazy, acknowledged AMP Kafka connection per application."""
import asyncio
import json
import logging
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
        self.closed = False
        self.pending = set()
        self.stopping = set()

    def _retire(self, producer, receipts):
        async def drain():
            await asyncio.gather(*receipts)
            try:
                await producer.stop()
            except Exception as exc:
                logging.getLogger(__name__).warning('AMP Kafka stop failed (%s)', type(exc).__name__)

        task = asyncio.create_task(drain())
        self.stopping.add(task)
        task.add_done_callback(self.stopping.discard)
        return task

    def _detach(self):
        # Called under lock. New writes cannot join the detached producer.
        if self.producer is not None:
            self._retire(self.producer, tuple(self.pending))
        self.producer = None
        self.connected = False
        self.pending.clear()

    async def _connection(self):
        cleanup = None
        try:
            async with self.lock:
                if self.closed:
                    raise RuntimeError('AMP Kafka publisher is closed')
                if self.producer is None:
                    if monotonic() < self.retry_at:
                        raise ConnectionError('AMP Kafka reconnect pending')
                    producer = AIOKafkaProducer(bootstrap_servers=list(self.brokers),
                                                enable_idempotence=True, request_timeout_ms=10000)
                    try:
                        await producer.start()
                    except BaseException:
                        self.retry_at = monotonic() + 1
                        cleanup = self._retire(producer, ())
                        raise
                    self.producer = producer
                receipt = asyncio.get_running_loop().create_future()
                self.pending.add(receipt)
                return self.producer, receipt
        finally:
            if cleanup is not None:
                await asyncio.shield(cleanup)

    async def publish(self, topic, aic, payload):
        if not self.brokers:
            return
        producer, receipt = await self._connection()
        try:
            await producer.send_and_wait(topic, payload, key=aic.encode())
        except (KafkaError, RuntimeError) as exc:
            async with self.lock:
                if self.producer is producer:
                    self.connected = False
                    if not getattr(exc, 'retriable', False):
                        self._detach()
                        self.retry_at = monotonic() + 1
            raise
        except asyncio.CancelledError:
            if self.producer is producer:
                self.connected = False
            raise
        else:
            if self.producer is producer:
                self.connected = True
        finally:
            receipt.set_result(None)
            self.pending.discard(receipt)

    async def close(self):
        async with self.lock:
            self.closed = True
            self._detach()
            stopping = tuple(self.stopping)
        if stopping:
            await asyncio.shield(asyncio.gather(*stopping))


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
