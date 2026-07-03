"""Tests for low-latency behavior: wake audio buffer and Played event."""
import asyncio
import logging
from typing import Final, Optional
from unittest.mock import patch

import pytest
from wyoming.audio import AudioChunk
from wyoming.client import AsyncClient
from wyoming.event import Event, async_read_event
from wyoming.pipeline import RunPipeline
from wyoming.satellite import RunSatellite
from wyoming.snd import Played
from wyoming.wake import Detection

from wyoming_satellite import (
    MicSettings,
    SatelliteSettings,
    SndSettings,
    WakeSettings,
    WakeStreamingSatellite,
)

from .shared import AUDIO_CHUNK, AUDIO_START, AUDIO_STOP, FakeStreamReaderWriter

_LOGGER = logging.getLogger()

TIMEOUT: Final = 1

CHUNK_BYTES: Final = 960  # 30ms @ 16Khz


class CountingMicClient(AsyncClient):
    """Mic client that sends chunks filled with an incrementing byte value."""

    def __init__(self) -> None:
        super().__init__()
        self._counter = 0

    async def read_event(self) -> Optional[Event]:
        await asyncio.sleep(AUDIO_CHUNK.seconds)
        self._counter += 1
        return AudioChunk(
            rate=16000,
            width=2,
            channels=1,
            audio=bytes([self._counter % 256] * CHUNK_BYTES),
        ).event()

    async def write_event(self, event: Event) -> None:
        # Output only
        pass


class DelayedWakeClient(AsyncClient):
    """Wake client that detects after a fixed number of audio chunks."""

    def __init__(self, detect_after_chunks: int = 3) -> None:
        super().__init__()
        self._detect_after_chunks = detect_after_chunks
        self._chunks_received = 0
        self._detection_event = asyncio.Event()
        self._detected = False

    async def read_event(self) -> Optional[Event]:
        await self._detection_event.wait()
        self._detection_event.clear()
        return Detection().event()

    async def write_event(self, event: Event) -> None:
        if AudioChunk.is_type(event.type) and (not self._detected):
            self._chunks_received += 1
            if self._chunks_received >= self._detect_after_chunks:
                self._detected = True
                self._detection_event.set()


class SndClient(AsyncClient):
    async def read_event(self) -> Optional[Event]:
        # Input only
        pass

    async def write_event(self, event: Event) -> None:
        pass


@pytest.mark.asyncio
async def test_wake_buffer_sends_pre_detection_audio() -> None:
    """Audio from before the Detection event must be sent to the server."""
    mic_client = CountingMicClient()
    wake_client = DelayedWakeClient(detect_after_chunks=3)

    with patch(
        "wyoming_satellite.satellite.SatelliteBase._make_mic_client",
        return_value=mic_client,
    ), patch(
        "wyoming_satellite.satellite.SatelliteBase._make_wake_client",
        return_value=wake_client,
    ):
        satellite = WakeStreamingSatellite(
            SatelliteSettings(
                mic=MicSettings(uri="test"),
                wake=WakeSettings(uri="test", buffer_seconds=0.5),
            )
        )

        async def event_from_satellite() -> Optional[Event]:
            return await async_read_event(server_io)

        satellite_task = asyncio.create_task(satellite.run(), name="satellite")

        server_io = FakeStreamReaderWriter()
        await satellite.set_server("test", server_io)  # type: ignore
        await satellite.event_from_server(RunSatellite().event())

        # Detection is sent first
        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert Detection.is_type(event.type), event

        # Then RunPipeline
        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert RunPipeline.is_type(event.type), event

        # The first audio chunk must contain buffered audio from *before* the
        # detection, starting with the very first mic chunk (byte value 1).
        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert AudioChunk.is_type(event.type), event
        chunk = AudioChunk.from_event(event)
        assert chunk.audio[0] == 1, "Buffered pre-detection audio was not sent first"
        assert len(chunk.audio) >= 3 * CHUNK_BYTES, "Buffer should contain all chunks seen before detection"

        await satellite.stop()
        await satellite_task


@pytest.mark.asyncio
async def test_wake_buffer_disabled() -> None:
    """With buffer_seconds=0, only live audio is streamed after detection."""
    mic_client = CountingMicClient()
    wake_client = DelayedWakeClient(detect_after_chunks=3)

    with patch(
        "wyoming_satellite.satellite.SatelliteBase._make_mic_client",
        return_value=mic_client,
    ), patch(
        "wyoming_satellite.satellite.SatelliteBase._make_wake_client",
        return_value=wake_client,
    ):
        satellite = WakeStreamingSatellite(
            SatelliteSettings(
                mic=MicSettings(uri="test"),
                wake=WakeSettings(uri="test", buffer_seconds=0),
            )
        )
        assert satellite._wake_audio_buffer is None

        async def event_from_satellite() -> Optional[Event]:
            return await async_read_event(server_io)

        satellite_task = asyncio.create_task(satellite.run(), name="satellite")

        server_io = FakeStreamReaderWriter()
        await satellite.set_server("test", server_io)  # type: ignore
        await satellite.event_from_server(RunSatellite().event())

        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert Detection.is_type(event.type), event

        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert RunPipeline.is_type(event.type), event

        # Only live, single-sized chunks should follow
        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert AudioChunk.is_type(event.type), event
        chunk = AudioChunk.from_event(event)
        assert len(chunk.audio) == CHUNK_BYTES

        await satellite.stop()
        await satellite_task


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_after_stop", [True, False])
async def test_played_sent_after_tts_audio_stop(disconnect_after_stop: bool) -> None:
    """Played must be sent to the server after TTS audio stops, regardless of
    whether the snd service is disconnected after each playback."""
    mic_client = CountingMicClient()
    wake_client = DelayedWakeClient(detect_after_chunks=10_000)  # never detects
    snd_client = SndClient()

    with patch(
        "wyoming_satellite.satellite.SatelliteBase._make_mic_client",
        return_value=mic_client,
    ), patch(
        "wyoming_satellite.satellite.SatelliteBase._make_wake_client",
        return_value=wake_client,
    ), patch(
        "wyoming_satellite.satellite.SatelliteBase._make_snd_client",
        return_value=snd_client,
    ):
        satellite = WakeStreamingSatellite(
            SatelliteSettings(
                mic=MicSettings(uri="test"),
                wake=WakeSettings(uri="test"),
                snd=SndSettings(
                    uri="test", disconnect_after_stop=disconnect_after_stop
                ),
            )
        )

        async def event_from_satellite() -> Optional[Event]:
            return await async_read_event(server_io)

        satellite_task = asyncio.create_task(satellite.run(), name="satellite")

        server_io = FakeStreamReaderWriter()
        await satellite.set_server("test", server_io)  # type: ignore

        # Wait for snd service task to be ready
        while satellite._snd_queue is None:
            await asyncio.sleep(0.01)

        # Fake TTS response
        await satellite.event_from_server(AUDIO_START.event())
        await satellite.event_from_server(AUDIO_CHUNK.event())
        await satellite.event_from_server(AUDIO_STOP.event())

        event = await asyncio.wait_for(event_from_satellite(), timeout=TIMEOUT)
        assert event is not None
        assert Played.is_type(event.type), event

        await satellite.stop()
        await satellite_task
