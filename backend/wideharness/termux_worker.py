"""Run the shared backend over the Android host's private pipes."""

from __future__ import annotations

import asyncio
import sys

from .worker import Output, WorkerConnection, frame, read_stream, write_stream


async def _run() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    incoming, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    outgoing, protocol = await loop.connect_write_pipe(lambda: asyncio.streams.FlowControlMixin(loop), sys.stdout.buffer)
    writer = asyncio.StreamWriter(outgoing, protocol, None, loop)
    output = Output(lambda data: write_stream(writer, data), incoming.close)

    def send_event(event):
        try:
            output.send(frame(event))
        except ValueError:
            output.abort()

    try:
        from .termux_backend import TermuxBackend

        backend = TermuxBackend(event_sink=send_event)
    except ModuleNotFoundError as error:
        output.send(frame({"fatal": f"聊天后端缺少 Python 模块：{error.name}", "code": "dependency_error"}))
    except Exception as error:
        output.send(frame({"fatal": str(error), "code": getattr(error, "code", "startup_error")}))
    else:
        output.send(frame({"ready": True}))
        try:
            await WorkerConnection(backend, output).run(lambda: read_stream(reader))
        except (EOFError, OSError, ValueError, TimeoutError):
            pass
        finally:
            await backend.close()
    finally:
        await output.close(drain=True)
        outgoing.close()
        incoming.close()


if __name__ == "__main__":
    asyncio.run(_run())
