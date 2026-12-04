"""Sleep-to-zero gateway: serves the browser viewer and runs the simulator only on demand.

When no browser is connected, only this lightweight process stays alive (no MuJoCo,
no PyTorch, no YOLO, no dog core). Opening the viewer wakes ``dog-sim --core`` as a
child process; after the last browser leaves and the idle timeout expires, the child
is stopped so all of its CPU and RAM return to the host.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import mimetypes
import os
import signal
import sys
import urllib.parse
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.asyncio.server import Request, Response, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("dog_sim_host.gateway")

DEFAULT_PORT = 8000
DEFAULT_SIM_PORT = 8780
DEFAULT_IDLE_TIMEOUT = 60.0
DEFAULT_STARTUP_TIMEOUT = 60.0
DEFAULT_STATIC_DIR = Path("/app/viewer")


def _response(
    status: int,
    reason: str,
    body: bytes,
    content_type: str = "text/plain; charset=utf-8",
    cache_control: str = "no-cache",
) -> Response:
    headers = Headers(
        [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Cache-Control", cache_control),
        ]
    )
    return Response(status, reason, headers, body)


class SimGateway:
    """Serves the static viewer and proxies WebSockets to an on-demand ``dog-sim`` child."""

    def __init__(
        self,
        static_dir: Path,
        sim_command: list[str],
        sim_port: int = DEFAULT_SIM_PORT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    ) -> None:
        self.static_dir = static_dir.resolve()
        self.sim_command = sim_command
        self.sim_port = sim_port
        self.idle_timeout = idle_timeout
        self.startup_timeout = startup_timeout
        self._clients = 0
        self._process: asyncio.subprocess.Process | None = None
        self._start_lock = asyncio.Lock()
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def simulator_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def process_request(
        self, _connection: ServerConnection, request: Request
    ) -> Response | None:
        """Serve ``/healthz`` and static viewer files; pass ``/ws`` to WebSocket handling."""
        path = urllib.parse.urlsplit(request.path).path
        if path == "/healthz":
            return _response(200, "OK", b"ok\n")
        upgrade = request.headers.get("Upgrade", "").lower()
        if path == "/ws" or upgrade == "websocket":
            return None
        return self._serve_static(path)

    def _serve_static(self, url_path: str) -> Response:
        rel = url_path.lstrip("/") or "index.html"
        try:
            target = (self.static_dir / rel).resolve()
        except ValueError:
            return _response(400, "Bad Request", b"bad path\n")
        if not target.is_relative_to(self.static_dir) or not target.is_file():
            return _response(404, "Not Found", b"not found\n")
        mime, _ = mimetypes.guess_type(target.name)
        content_type = mime or "application/octet-stream"
        cache = (
            "public, max-age=31536000, immutable"
            if rel.startswith("assets/")
            else "no-cache"
        )
        return _response(200, "OK", target.read_bytes(), content_type, cache)

    async def _ensure_running(self) -> None:
        async with self._start_lock:
            if self.simulator_running:
                return
            log.info("Waking simulator: %s", " ".join(self.sim_command))
            proc = await asyncio.create_subprocess_exec(*self.sim_command)
            self._process = proc
            deadline = asyncio.get_running_loop().time() + self.startup_timeout
            while asyncio.get_running_loop().time() < deadline:
                if proc.returncode is not None:
                    self._process = None
                    raise RuntimeError(
                        f"simulator exited during startup (code {proc.returncode})"
                    )
                try:
                    _reader, writer = await asyncio.open_connection(
                        "127.0.0.1", self.sim_port
                    )
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                    log.info("Simulator ready on ws://127.0.0.1:%d", self.sim_port)
                    return
                except OSError:
                    await asyncio.sleep(0.15)
            await self._terminate_process()
            raise TimeoutError(
                f"simulator did not listen on port {self.sim_port} within {self.startup_timeout}s"
            )

    async def _terminate_process(self) -> None:
        proc = self._process
        self._process = None
        if proc is None or proc.returncode is not None:
            return
        log.info("Stopping idle simulator (pid %d)", proc.pid)
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            log.warning("Simulator did not stop in time; killing pid %d", proc.pid)
            proc.kill()
            await proc.wait()

    async def stop_simulator(self) -> None:
        """Stop the child simulator if it is running."""
        if self._idle_task is not None:
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
            self._idle_task = None
        async with self._start_lock:
            await self._terminate_process()

    async def _stop_after_idle(self) -> None:
        await asyncio.sleep(self.idle_timeout)
        if self._clients == 0:
            async with self._start_lock:
                if self._clients == 0:
                    await self._terminate_process()

    async def _handle_ws(self, client: ServerConnection) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        self._clients += 1
        try:
            await self._ensure_running()
            upstream_url = f"ws://127.0.0.1:{self.sim_port}"
            async with connect(upstream_url, max_size=None) as upstream:
                to_upstream = asyncio.create_task(_pipe(client, upstream))
                to_client = asyncio.create_task(_pipe(upstream, client))
                done, pending = await asyncio.wait(
                    {to_upstream, to_client}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                for task in (*done, *pending):
                    with contextlib.suppress(asyncio.CancelledError, ConnectionClosed):
                        await task
        except (ConnectionClosed, OSError, RuntimeError, TimeoutError) as error:
            log.warning("WebSocket session ended: %s", error)
        finally:
            self._clients -= 1
            if self._clients == 0:
                self._idle_task = asyncio.create_task(self._stop_after_idle())

    async def serve_forever(self, host: str, port: int) -> None:
        """Run the HTTP + WebSocket gateway until cancelled."""
        async with serve(
            self._handle_ws,
            host,
            port,
            process_request=self.process_request,
            max_size=None,
        ):
            log.info(
                "Simulator gateway on http://%s:%d (idle sleep after %.0fs)",
                host,
                port,
                self.idle_timeout,
            )
            try:
                await asyncio.Future()
            finally:
                await self.stop_simulator()


async def _pipe(source, target) -> None:
    async for message in source:
        await target.send(message)


def build_sim_command(
    sim_port: int,
    with_core: bool = True,
    core_detector: bool = False,
) -> list[str]:
    """Build the command line for the on-demand simulator child process."""
    cmd = [
        sys.executable,
        "-m",
        "dog_sim_host.app",
        "--host",
        "127.0.0.1",
        "--port",
        str(sim_port),
    ]
    if with_core:
        cmd.extend(["--core", "--webcam", "-1", "--no-mic"])
        if core_detector:
            cmd.append("--core-detector")
    return cmd


def main() -> None:
    """Parse CLI / env options and run the sleep-to-zero simulator gateway."""
    parser = argparse.ArgumentParser(
        description="On-demand gateway for the dog simulator (sleeps when idle)"
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind address")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", DEFAULT_PORT)),
        help="HTTP + WebSocket port (default: $PORT or 8000)",
    )
    parser.add_argument(
        "--sim-port",
        type=int,
        default=DEFAULT_SIM_PORT,
        help="Internal localhost port for the simulator child",
    )
    parser.add_argument(
        "--static-dir",
        type=Path,
        default=Path(os.environ.get("SIM_STATIC_DIR", DEFAULT_STATIC_DIR)),
        help="Directory with the built dog-simulator viewer",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=float(os.environ.get("SIM_IDLE_TIMEOUT", DEFAULT_IDLE_TIMEOUT)),
        help="Seconds after the last viewer leaves before stopping the simulator",
    )
    parser.add_argument(
        "--no-core",
        action="store_true",
        help="Run the simulator without the dog core",
    )
    parser.add_argument(
        "--core-detector",
        action="store_true",
        default=os.environ.get("SIM_CORE_DETECTOR", "").lower() in {"1", "true", "yes"},
        help="Use the core's own detector instead of the bundled bone-detector.pt",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    gateway = SimGateway(
        static_dir=args.static_dir,
        sim_command=build_sim_command(
            args.sim_port,
            with_core=not args.no_core,
            core_detector=args.core_detector,
        ),
        sim_port=args.sim_port,
        idle_timeout=args.idle_timeout,
    )
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        asyncio.run(gateway.serve_forever(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
