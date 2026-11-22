"""Share identical work only while it is running; completed results are discarded."""

import asyncio

_running = {}


async def singleflight(key, callback):
    key = (asyncio.get_running_loop(), key)
    task = _running.get(key)
    if task is None or task.done():
        task = asyncio.create_task(callback())
        _running[key] = task

        def discard(finished):
            if _running.get(key) is finished:
                _running.pop(key, None)
            if not finished.cancelled():
                finished.exception()  # Retrieve failures even if every HTTP caller disconnected.

        task.add_done_callback(discard)
    return await asyncio.shield(task)
