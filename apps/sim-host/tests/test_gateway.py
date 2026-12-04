"""Tests for the sleep-to-zero simulator gateway and headless audio adapters."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import threading
import urllib.request
from pathlib import Path

from dog_sim_host.core_adapters import SilentAudioModel, SilentMicrophone
from dog_sim_host.gateway import SimGateway, build_sim_command
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_build_sim_command_with_core_defaults() -> None:
    cmd = build_sim_command(8780)
    assert cmd[:3] == [sys.executable, "-m", "dog_sim_host.app"]
    assert "--host" in cmd and "127.0.0.1" in cmd
    assert "--core" in cmd
    assert "--no-mic" in cmd
    assert "--webcam" in cmd and "-1" in cmd
    assert "--core-detector" not in cmd

    cmd_core_det = build_sim_command(8780, core_detector=True)
    assert "--core-detector" in cmd_core_det


def test_silent_microphone_and_audio_model() -> None:
    mic = SilentMicrophone(samplerate=16000, blocksize=4000)
    mic.start()
    assert mic.active
    mic.stop()
    assert not mic.active
    data, overflowed = mic.read(160)
    assert len(data) == 320
    assert overflowed is False

    stop_event = threading.Event()
    stop_event.set()
    audio = SilentAudioModel()
    assert list(audio.get_transcription_stream(mic, None, stop_event)) == []  # type: ignore[arg-type]


def test_gateway_static_healthz_and_sleep_to_zero(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('hi');", encoding="utf-8")

    sim_port = _free_port()
    gateway_port = _free_port()

    # Tiny fake simulator child that echoes text and binary WebSocket messages.
    echo_script = (
        "import asyncio, signal\n"
        "from websockets.asyncio.server import serve\n"
        "async def echo(ws):\n"
        "    async for msg in ws:\n"
        "        await ws.send(msg)\n"
        "async def main():\n"
        f"    async with serve(echo, '127.0.0.1', {sim_port}):\n"
        "        await asyncio.Future()\n"
        "signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))\n"
        "try:\n"
        "    asyncio.run(main())\n"
        "except KeyboardInterrupt:\n"
        "    pass\n"
    )
    gateway = SimGateway(
        static_dir=tmp_path,
        sim_command=[sys.executable, "-c", echo_script],
        sim_port=sim_port,
        idle_timeout=0.25,
        startup_timeout=10.0,
    )

    async def exercise() -> None:
        async with serve(
            gateway._handle_ws,
            "127.0.0.1",
            gateway_port,
            process_request=gateway.process_request,
        ):
            try:
                # 1. /healthz and static files work without waking the simulator.
                health = await asyncio.to_thread(
                    lambda: urllib.request.urlopen(
                        f"http://127.0.0.1:{gateway_port}/healthz"
                    ).read()
                )
                assert health == b"ok\n"
                index = await asyncio.to_thread(
                    lambda: urllib.request.urlopen(
                        f"http://127.0.0.1:{gateway_port}/"
                    ).read()
                )
                assert index == b"<html>ok</html>"
                assert not gateway.simulator_running

                # 2. Opening /ws wakes the simulator and proxies text + binary messages.
                async with connect(f"ws://127.0.0.1:{gateway_port}/ws") as ws:
                    assert gateway.simulator_running
                    await ws.send('{"type":"ping"}')
                    assert await ws.recv() == '{"type":"ping"}'
                    await ws.send(b"\x00\xff\xd8")
                    assert await ws.recv() == b"\x00\xff\xd8"

                # 3. After disconnect + idle_timeout, the simulator stops automatically.
                for _ in range(30):
                    if not gateway.simulator_running:
                        break
                    await asyncio.sleep(0.05)
                assert not gateway.simulator_running
            finally:
                with contextlib.suppress(Exception):
                    await gateway.stop_simulator()

    asyncio.run(exercise())
