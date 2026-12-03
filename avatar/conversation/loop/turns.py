"""Consume one visible stream; reset uncommitted deltas on interruption."""
import asyncio
import time
from contextlib import aclosing

from fastapi import HTTPException

from avatar.core.execution import check_execution_async, check_stream_execution
from avatar.conversation.loop.store import RunConflict
from avatar.models.client import ModelResult


_STREAM_CHECK_SECONDS = 1.5


async def _checked_events(source, check_writer):
    clock = asyncio.get_running_loop().time
    queue = asyncio.Queue(maxsize=1)

    async def receive():
        try:
            async with aclosing(source):
                async for event in source:
                    await queue.put((event, None))
        except Exception as error:
            await queue.put((None, error))
        else:
            await queue.put((None, None))

    producer = asyncio.create_task(receive())
    deadline = clock() + _STREAM_CHECK_SECONDS
    try:
        while True:
            if producer.done() and queue.empty():
                await producer
                return
            if clock() >= deadline:
                await check_stream_execution(check_writer)
                deadline = clock() + _STREAM_CHECK_SECONDS
            try:
                async with asyncio.timeout_at(deadline):
                    event, error = await queue.get()
            except TimeoutError:
                continue
            if error is not None:
                raise error
            if event is None:
                return
            yield event
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


async def stream_final(source, emit, validate, progress=None, *, check_writer=None):
    # Expose the first delta immediately, then validate and emit batches instead of querying SQL per token.
    chunks, pending = [], []
    final = None
    next_emit = 0
    try:
        async with aclosing(_checked_events(source, check_writer)) as checked:
            async for event in checked:
                if event.get('reset_reply'):
                    chunks.clear()
                    pending.clear()
                    next_emit = 0
                    if progress: progress(event)
                    continue
                if event['type'] == 'delta':
                    pending.append(event['text'])
                    if time.monotonic() < next_emit:
                        continue
                elif event['type'] == 'usage':
                    final = event
                elif event['type'] == 'status':
                    if progress:
                        progress(event)
                    continue
                else:
                    continue
                if final is not None:
                    await check_execution_async(validate)
                if pending:
                    text = ''.join(pending)
                    chunks.append(text)
                    emit(text)
                    pending.clear()
                    next_emit = time.monotonic() + .1
        if final is None:
            raise HTTPException(502, '模型流缺少结束回执，未保存回答')
    except (HTTPException, RunConflict):
        if chunks and progress:
            progress({'type':'status', 'stage':'thinking', 'reset_reply':True, 'message':'本步回答未完成，正在核对进度'})
        raise
    return ModelResult(''.join(chunks), final['usage'], tool_calls=tuple(final.get('tool_calls', ())),
                       finish_reason=final.get('finish_reason'),
                       partial_tool_calls=tuple(final.get('partial_tool_calls', ())), replay=final.get('replay'))
