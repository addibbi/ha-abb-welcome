"""Optional loopback smoke test against a real go2rtc binary."""

from __future__ import annotations

import asyncio
import os
import socket
from pathlib import Path

import pytest
from test_onvif_backchannel_rtsp import _read_response, _start_server


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_tcp(port: int, process: asyncio.subprocess.Process) -> None:
    for _attempt in range(100):
        if process.returncode is not None:
            output = await process.stdout.read() if process.stdout else b""
            raise AssertionError(
                f"go2rtc exited before listening ({process.returncode}): "
                f"{output.decode(errors='replace')}"
            )
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.05)
            continue
        writer.close()
        await writer.wait_closed()
        del reader
        return
    raise AssertionError(f"go2rtc did not listen on 127.0.0.1:{port}")


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except TimeoutError:
        process.kill()
        await process.wait()


def test_go2rtc_negotiates_the_onvif_backchannel(tmp_path: Path) -> None:
    """Exercise the DESCRIBE/SETUP/PLAY sequence used by current go2rtc."""
    binary = os.environ.get("GO2RTC_BIN", "")
    if not binary:
        pytest.skip("set GO2RTC_BIN to run the real-client smoke test")
    binary_path = Path(binary)
    if not binary_path.is_file():
        pytest.fail(f"GO2RTC_BIN does not exist: {binary_path}")

    async def _exercise() -> None:
        upstream, played, sessions, _teardowns = await _start_server()
        api_port = _unused_tcp_port()
        rtsp_port = _unused_tcp_port()
        config = tmp_path / "go2rtc.yaml"
        config.write_text(
            "\n".join(
                (
                    "api:",
                    f'  listen: "127.0.0.1:{api_port}"',
                    "rtsp:",
                    f'  listen: "127.0.0.1:{rtsp_port}"',
                    "webrtc:",
                    '  listen: ""',
                    "streams:",
                    f'  abb_smoke: "{upstream.url}#backchannel=1"',
                    "",
                )
            ),
            encoding="utf-8",
        )
        process = await asyncio.create_subprocess_exec(
            str(binary_path),
            "-config",
            str(config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        downstream_writer: asyncio.StreamWriter | None = None
        try:
            await _wait_for_tcp(rtsp_port, process)
            downstream_reader, downstream_writer = await asyncio.open_connection(
                "127.0.0.1", rtsp_port
            )
            downstream_writer.write(
                (
                    "DESCRIBE "
                    f"rtsp://127.0.0.1:{rtsp_port}/abb_smoke?backchannel=1 "
                    "RTSP/1.0\r\n"
                    "CSeq: 1\r\n"
                    "Accept: application/sdp\r\n\r\n"
                ).encode()
            )
            await downstream_writer.drain()
            status, _headers, body = await _read_response(downstream_reader)
            assert status == "RTSP/1.0 200 OK"
            assert b"PCMA/8000" in body
            await asyncio.wait_for(played.wait(), timeout=3)
            assert len(sessions) == 1
            assert sessions[0].backchannel_negotiated
            assert sessions[0].backchannel_channels == (4, 5)
        finally:
            if downstream_writer is not None:
                downstream_writer.close()
                await downstream_writer.wait_closed()
            await _stop_process(process)
            await upstream.stop()

    asyncio.run(_exercise())
