from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np
import sounddevice as sd

# ---------------------------------------------------------------------------
# macOS: CoreAudio HAL helpers for switching the system default output device.
# Imported lazily so the rest of the app works on Windows/Linux without PyObjC.
# ---------------------------------------------------------------------------

def _load_coreaudio():
    """Return the CoreAudio module and objc module, or (None, None) if unavailable."""
    try:
        import CoreAudio as _ca
        import objc as _objc
        return _ca, _objc
    except ImportError:
        return None, None


def _ca_make_addr(ca, selector: int):
    return ca.AudioObjectPropertyAddress(
        selector,
        ca.kAudioObjectPropertyScopeGlobal,
        ca.kAudioObjectPropertyElementMain,
    )


def _ca_get_cfstring(ca, objc_mod, device_id: int, selector: int) -> Optional[str]:
    try:
        addr = _ca_make_addr(ca, selector)
        _, size = ca.AudioObjectGetPropertyDataSize(device_id, addr, 0, None, None)
        buf = bytearray(size)
        ca.AudioObjectGetPropertyData(device_id, addr, 0, b'', size, buf)
        ptr = struct.unpack_from('Q', buf, 0)[0]
        return str(objc_mod.objc_object(c_void_p=ptr)) if ptr else None
    except Exception:
        return None


def _ca_get_device_id(ca, selector: int) -> int:
    addr = _ca_make_addr(ca, selector)
    _, size = ca.AudioObjectGetPropertyDataSize(ca.kAudioObjectSystemObject, addr, 0, None, None)
    buf = bytearray(size)
    ca.AudioObjectGetPropertyData(ca.kAudioObjectSystemObject, addr, 0, b'', size, buf)
    return struct.unpack_from('I', buf, 0)[0]


def _ca_set_device_id(ca, selector: int, device_id: int) -> int:
    addr = _ca_make_addr(ca, selector)
    data = struct.pack('I', device_id)
    return ca.AudioObjectSetPropertyData(ca.kAudioObjectSystemObject, addr, 0, b'', 4, data)


def _ca_all_device_ids(ca) -> Tuple[int, ...]:
    addr = _ca_make_addr(ca, ca.kAudioHardwarePropertyDevices)
    _, size = ca.AudioObjectGetPropertyDataSize(ca.kAudioObjectSystemObject, addr, 0, None, None)
    buf = bytearray(size)
    ca.AudioObjectGetPropertyData(ca.kAudioObjectSystemObject, addr, 0, b'', size, buf)
    return struct.unpack_from(f'{size // 4}I', buf)


def _ca_find_device_id_by_name(ca, objc_mod, name: str) -> Optional[int]:
    for did in _ca_all_device_ids(ca):
        device_name = _ca_get_cfstring(ca, objc_mod, did, ca.kAudioObjectPropertyName)
        if device_name and device_name.lower() == name.lower():
            return did
    return None


@dataclass
class _SavedSystemOutput:
    """Snapshot of macOS system output device IDs taken before routing starts."""
    default_output_id: int
    default_system_id: int


# AVFoundation authorization status codes for AVMediaTypeAudio.
_AVF_NOT_DETERMINED = 0
_AVF_RESTRICTED = 1
_AVF_DENIED = 2
_AVF_AUTHORIZED = 3


def ensure_microphone_access(timeout: float = 60.0) -> Tuple[bool, str]:
    """macOS: make sure microphone (audio-input) permission is resolved BEFORE
    any input stream is opened.

    Capturing from a loopback device counts as microphone access under macOS
    TCC. If the permission is still "not determined" when PortAudio opens the
    input stream, the TCC prompt interrupts the in-flight CoreAudio call and the
    process crashes. Requesting access up front and waiting for the user's answer
    avoids that crash.

    Returns (granted, status). On non-macOS, or if AVFoundation is unavailable,
    returns (True, ...) so the caller proceeds as before.
    """
    if sys.platform != "darwin":
        return True, "not-macos"
    try:
        import AVFoundation as AVF
    except ImportError:
        return True, "avfoundation-unavailable"

    media = AVF.AVMediaTypeAudio
    status = AVF.AVCaptureDevice.authorizationStatusForMediaType_(media)
    if status == _AVF_AUTHORIZED:
        return True, "authorized"
    if status in (_AVF_DENIED, _AVF_RESTRICTED):
        return False, "denied"

    # Not determined: trigger the prompt and wait for the user's response. The
    # completion handler runs on a background GCD queue, so waiting here is safe.
    event = threading.Event()
    result = {"granted": False}

    def handler(granted) -> None:
        result["granted"] = bool(granted)
        event.set()

    AVF.AVCaptureDevice.requestAccessForMediaType_completionHandler_(media, handler)
    event.wait(timeout)
    return result["granted"], ("authorized" if result["granted"] else "denied")



# Substrings that identify a device as a system-audio capture source rather than
# a physical microphone. Matching is case-insensitive.
_LOOPBACK_NAME_HINTS = (
    "blackhole",
    "soundflower",
    "loopback",
    "vb-audio",
    "vb-cable",
    "cable output",
    "stereo mix",
    "wave out mix",
    "what u hear",
    "what you hear",
)
_MONITOR_NAME_HINTS = (
    ".monitor",
    "monitor of",
    "monitor source",
)

KIND_MICROPHONE = "Microphone / Input"
KIND_SYSTEM_LOOPBACK = "System Audio (loopback)"
KIND_SYSTEM_MONITOR = "System Audio (monitor)"


@dataclass
class AudioDevice:
    index: int
    name: str
    max_input_channels: int
    max_output_channels: int
    default_samplerate: float


@dataclass
class AudioSource:
    """A capturable source: a physical input, or a system-audio capture device."""

    index: int
    name: str
    channels: int
    samplerate: float
    kind: str
    # True when the source must be opened as a WASAPI loopback of an output
    # device (Windows). In that case `index` points at an *output* device.
    is_wasapi_loopback: bool = False

    @property
    def is_system_audio(self) -> bool:
        return self.kind in (KIND_SYSTEM_LOOPBACK, KIND_SYSTEM_MONITOR)


class _RingBuffer:
    """Preallocated single-producer / single-consumer float32 ring buffer.

    The producer (capture callback or file reader) writes frames; the consumer
    (the output stream callback) reads them. Nothing is allocated after
    construction, so the real-time output callback never touches the heap — the
    main cause of audible dropouts. A short lock keeps the read/write indices
    consistent across the two threads; the critical sections are O(1) index math
    plus one contiguous copy.
    """

    def __init__(self, capacity_frames: int, channels: int) -> None:
        self._buf = np.zeros((capacity_frames, channels), dtype=np.float32)
        self._cap = capacity_frames
        self._channels = channels
        self._read = 0
        self._count = 0  # frames currently buffered
        self._lock = threading.Lock()

    def _write_locked(self, data: np.ndarray) -> None:
        n = data.shape[0]
        write = (self._read + self._count) % self._cap
        end = write + n
        if end <= self._cap:
            self._buf[write:end] = data
        else:
            first = self._cap - write
            self._buf[write:] = data[:first]
            self._buf[: n - first] = data[first:]
        self._count += n

    def write(self, data: np.ndarray) -> None:
        """Append frames, dropping the oldest buffered audio if the buffer is
        full. Keeps the most recent audio so playback stays near real time."""
        n = data.shape[0]
        if n == 0:
            return
        with self._lock:
            if n >= self._cap:
                # The new block alone fills (or exceeds) the buffer: keep its tail.
                data = data[-self._cap :]
                n = data.shape[0]
                self._read = 0
                self._count = 0
            free = self._cap - self._count
            if n > free:
                drop = n - free
                self._read = (self._read + drop) % self._cap
                self._count -= drop
            self._write_locked(data)

    def write_if_room(self, data: np.ndarray) -> bool:
        """Append frames only if they all fit without dropping. Returns False
        (writing nothing) when the buffer is too full — used for file playback
        backpressure, which waits and retries instead of dropping audio."""
        n = data.shape[0]
        if n == 0:
            return True
        with self._lock:
            if n > self._cap - self._count:
                return False
            self._write_locked(data)
            return True

    def trim(self, max_frames: int) -> None:
        """Drop the oldest frames so at most `max_frames` remain. Bounds the
        live-capture latency: input and output run on independent clocks, so
        without this the backlog (and the delay) would grow with drift."""
        with self._lock:
            if self._count > max_frames:
                drop = self._count - max_frames
                self._read = (self._read + drop) % self._cap
                self._count -= drop

    def read_into(self, out: np.ndarray) -> int:
        """Fill `out` with buffered frames (zero-padding any shortfall) and
        return how many real frames were available."""
        frames = out.shape[0]
        with self._lock:
            avail = frames if self._count >= frames else self._count
            if avail:
                end = self._read + avail
                if end <= self._cap:
                    out[:avail] = self._buf[self._read : end]
                else:
                    first = self._cap - self._read
                    out[:first] = self._buf[self._read :]
                    out[first:avail] = self._buf[: avail - first]
                self._read = end % self._cap
                self._count -= avail
            if avail < frames:
                out[avail:] = 0
            return avail

    def pending_frames(self) -> int:
        with self._lock:
            return self._count


class _OutputWorker:
    def __init__(
        self,
        device_index: int,
        channels: int,
        samplerate: float,
        blocksize: int,
        latency: str | float = "low",
    ) -> None:
        self.device_index = device_index
        self.channels = channels
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.latency = latency
        # Keep the live-capture backlog tight (~80 ms) so clock drift is trimmed
        # before it becomes an audible delay; a couple of blocks still fit so
        # ordinary scheduling jitter does not cause drops.
        self._max_pending = max(blocksize * 2, int(samplerate * 0.08))
        # The ring holds well above the drift cap so file-playback backpressure
        # (which fills it rather than dropping) has room and never underruns.
        capacity = max(self._max_pending * 4, blocksize * 8, int(samplerate * 0.5))
        self._ring = _RingBuffer(capacity, channels)
        self._stream: sd.OutputStream | None = None

    def start(self) -> None:
        def callback(outdata: np.ndarray, frames: int, _time, _status) -> None:
            # Pure copy out of the preallocated ring — no allocation, no locks
            # beyond the ring's O(1) index update. Underflow zero-pads itself.
            self._ring.read_into(outdata)

        self._stream = sd.OutputStream(
            device=self.device_index,
            channels=self.channels,
            samplerate=self.samplerate,
            blocksize=self.blocksize,
            dtype="float32",
            callback=callback,
            # "low" requests the device's smallest stable buffer, minimizing
            # routing delay. Raise to "high" if a particular device drops out.
            latency=self.latency,
        )
        self._stream.start()

    def push_chunk(self, chunk: np.ndarray, block: bool = False) -> None:
        if not block:
            # Live capture: never block the audio thread. Append and trim the
            # backlog back to the drift cap so delay stays bounded.
            self._ring.write(chunk)
            self._ring.trim(self._max_pending)
            return
        # Backpressure mode (file playback): wait for room instead of dropping,
        # so decoding is throttled to playback speed. Bail out once the stream
        # is torn down by stop().
        while self._stream is not None:
            if self._ring.write_if_room(chunk):
                return
            time.sleep(0.005)

    def pending_frames(self) -> int:
        return self._ring.pending_frames()

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None


class AudioRouter:
    def __init__(self) -> None:
        self._input_stream: sd.InputStream | None = None
        self._file_proc: subprocess.Popen | None = None
        self._file_thread: threading.Thread | None = None
        # Output workers are fanned out to directly from the producer (capture
        # callback or file reader) — no dispatcher thread or intermediate queue,
        # so audio reaches the devices with one fewer thread hop of delay. Held
        # as an immutable tuple so the capture callback can iterate it without
        # locking while stop() swaps it out.
        self._workers: Tuple[_OutputWorker, ...] = ()
        self._routing_active = threading.Event()
        self._channels = 2
        self._samplerate = 48000.0
        self._blocksize = 256
        # Request the smallest stable device buffer on both input and output so
        # routing adds as little delay as possible. "low" can be raised to
        # "high" if a specific device glitches, trading latency for safety.
        self._latency: str | float = "low"
        self._saved_system_output: Optional[_SavedSystemOutput] = None
        # While routing, the system output is pinned to the device whose audio
        # we capture, so the signal is never lost if the user switches outputs
        # mid-routing. One watcher thread enforces this; the pinned target is
        # platform-specific:
        #   macOS  - the loopback device's CoreAudio ID (output is forced to it).
        #   Linux  - the PulseAudio/PipeWire sink whose monitor we tap.
        self._loopback_device_id: Optional[int] = None
        self._locked_sink_name: Optional[str] = None
        self._output_lock_running = threading.Event()
        self._output_lock_thread: Optional[threading.Thread] = None
        # Peak amplitude (0..1) of the most recent captured block, for the UI to
        # show whether the source is actually receiving audio.
        self._input_level = 0.0

    # ----- device discovery -------------------------------------------------

    def refresh_devices(self) -> None:
        """Force PortAudio to re-scan the available audio devices.

        PortAudio snapshots the device list when it initializes and never
        re-scans on its own, so `sd.query_devices()` keeps returning that stale
        snapshot even after a device is plugged in or removed. Terminating and
        re-initializing PortAudio rebuilds the list. This tears down any open
        streams, so it must only be called while nothing is routing.
        """
        if self.is_running():
            raise RuntimeError("Cannot refresh devices while routing is active.")
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            # If re-init fails for any reason, fall back to the cached list
            # rather than leaving PortAudio in a torn-down state.
            try:
                sd._initialize()
            except Exception:
                pass

    @staticmethod
    def _wasapi_hostapi_index() -> Optional[int]:
        for index, hostapi in enumerate(sd.query_hostapis()):
            if "wasapi" in hostapi["name"].lower():
                return index
        return None

    @staticmethod
    def _classify_input(name: str) -> str:
        lowered = name.lower()
        if any(hint in lowered for hint in _LOOPBACK_NAME_HINTS):
            return KIND_SYSTEM_LOOPBACK
        if any(hint in lowered for hint in _MONITOR_NAME_HINTS):
            return KIND_SYSTEM_MONITOR
        return KIND_MICROPHONE

    @staticmethod
    def list_devices() -> List[AudioDevice]:
        devices = []
        for index, item in enumerate(sd.query_devices()):
            devices.append(
                AudioDevice(
                    index=index,
                    name=item["name"],
                    max_input_channels=int(item["max_input_channels"]),
                    max_output_channels=int(item["max_output_channels"]),
                    default_samplerate=float(item["default_samplerate"]),
                )
            )
        return devices

    @staticmethod
    def _is_loopback_device(name: str) -> bool:
        """True for virtual loopback/capture devices that must not appear as outputs."""
        lowered = name.lower()
        return any(hint in lowered for hint in (*_LOOPBACK_NAME_HINTS, *_MONITOR_NAME_HINTS))

    def list_output_devices(self) -> List[AudioDevice]:
        return [
            device for device in self.list_devices()
            if device.max_output_channels > 0 and not self._is_loopback_device(device.name)
        ]

    def list_sources(self) -> List[AudioSource]:
        """Every capturable source: physical inputs, monitor/loopback inputs, and
        (on Windows) output devices exposed as WASAPI loopback sources."""
        sources: List[AudioSource] = []
        devices = sd.query_devices()

        for index, item in enumerate(devices):
            if int(item["max_input_channels"]) > 0:
                sources.append(
                    AudioSource(
                        index=index,
                        name=item["name"],
                        channels=int(item["max_input_channels"]),
                        samplerate=float(item["default_samplerate"]),
                        kind=self._classify_input(item["name"]),
                    )
                )

        if sys.platform.startswith("win"):
            wasapi_index = self._wasapi_hostapi_index()
            if wasapi_index is not None:
                for index, item in enumerate(devices):
                    if item["hostapi"] == wasapi_index and int(item["max_output_channels"]) > 0:
                        sources.append(
                            AudioSource(
                                index=index,
                                name=item["name"],
                                channels=int(item["max_output_channels"]),
                                samplerate=float(item["default_samplerate"]),
                                kind=KIND_SYSTEM_LOOPBACK,
                                is_wasapi_loopback=True,
                            )
                        )
        return sources

    def has_system_audio_source(self) -> bool:
        return any(source.is_system_audio for source in self.list_sources())

    def default_system_source(self) -> Optional[AudioSource]:
        """The system-audio source to capture automatically (no UI selection),
        chosen per-OS so it follows the device the system is actually playing on:

        - macOS  : the loopback device (BlackHole); start() switches the system
                   output to it and restores on stop.
        - Windows: the WASAPI loopback of the current default output device
                   (non-intrusive — audio keeps playing on it).
        - Linux  : the PulseAudio/PipeWire monitor of the current default sink
                   (non-intrusive).
        """
        system_sources = [source for source in self.list_sources() if source.is_system_audio]
        if not system_sources:
            return None

        if sys.platform.startswith("win"):
            default_output = self._default_output_index()
            if default_output is not None:
                for source in system_sources:
                    if source.is_wasapi_loopback and source.index == default_output:
                        return source
            for source in system_sources:
                if source.is_wasapi_loopback:
                    return source
            return system_sources[0]

        if sys.platform.startswith("linux") or sys.platform.startswith("freebsd"):
            monitor_name = self._linux_default_monitor_name()
            if monitor_name:
                for source in system_sources:
                    if source.kind == KIND_SYSTEM_MONITOR and monitor_name.lower() in source.name.lower():
                        return source
            for source in system_sources:
                if source.kind == KIND_SYSTEM_MONITOR:
                    return source
            return system_sources[0]

        # macOS and anything else: prefer an explicit loopback device.
        for source in system_sources:
            if source.kind == KIND_SYSTEM_LOOPBACK:
                return source
        return system_sources[0]

    @staticmethod
    def _default_output_index() -> Optional[int]:
        """PortAudio index of the current default output device, if known."""
        try:
            default = sd.default.device
            output_index = default[1] if isinstance(default, (list, tuple)) else None
            if output_index is not None and output_index >= 0:
                return int(output_index)
        except Exception:
            pass
        return None

    @staticmethod
    def _linux_default_sink() -> Optional[str]:
        """The current default PulseAudio/PipeWire sink name, via `pactl`.
        Returns None if pactl is unavailable or the query fails."""
        if not shutil.which("pactl"):
            return None
        try:
            result = subprocess.run(
                ["pactl", "get-default-sink"],
                capture_output=True, text=True, timeout=2.0,
            )
            sink = result.stdout.strip()
            return sink or None
        except Exception:
            return None

    @classmethod
    def _linux_default_monitor_name(cls) -> Optional[str]:
        """Best-effort: the monitor source name of the current default sink,
        via `pactl`. Returns None if pactl is unavailable."""
        sink = cls._linux_default_sink()
        return f"{sink}.monitor" if sink else None

    @staticmethod
    def system_audio_setup_hint() -> str:
        if sys.platform == "darwin":
            return (
                "No system-audio source found.\n\n"
                "macOS cannot capture app/system playback without a virtual audio "
                "device. Install BlackHole (free):\n"
                "    brew install blackhole-2ch\n\n"
                "That's all — the app switches the system output to BlackHole when "
                "you press Start and restores it when you press Stop. No manual "
                "Audio MIDI Setup needed."
            )
        if sys.platform.startswith("win"):
            return (
                "No system-audio source found.\n\n"
                "Pick a '(loopback)' source to capture whatever your speakers are "
                "playing. If none appear, enable 'Stereo Mix' in Windows sound "
                "settings, or install VB-CABLE."
            )
        return (
            "No system-audio source found.\n\n"
            "On Linux, select a 'Monitor of <device>' source to capture system "
            "playback. Ensure PulseAudio or PipeWire is running."
        )

    # ----- media files -------------------------------------------------------

    @staticmethod
    def ffmpeg_path() -> Optional[str]:
        return shutil.which("ffmpeg")

    @staticmethod
    def ffmpeg_available() -> bool:
        return AudioRouter.ffmpeg_path() is not None

    @staticmethod
    def ffmpeg_missing_hint() -> str:
        if sys.platform == "darwin":
            return "ffmpeg is required to play media files. Install it with:\n    brew install ffmpeg"
        if sys.platform.startswith("win"):
            return (
                "ffmpeg is required to play media files. Install it with:\n"
                "    winget install Gyan.FFmpeg\n"
                "or download from https://ffmpeg.org/download.html and add it to PATH."
            )
        return (
            "ffmpeg is required to play media files. Install it with your package\n"
            "manager, e.g.  sudo apt install ffmpeg"
        )

    # ----- format negotiation ------------------------------------------------

    @staticmethod
    def _candidate_samplerates(preferred: float, output_devices: List[int]) -> List[float]:
        device_defaults = [float(sd.query_devices(device_id)["default_samplerate"]) for device_id in output_devices]
        common_rates = [preferred, *device_defaults, 48000.0, 44100.0, 32000.0, 96000.0]
        candidates: List[float] = []
        for rate in common_rates:
            if rate <= 0 or rate in candidates:
                continue
            candidates.append(rate)
        return candidates

    def _input_extra_settings(self, source: AudioSource):
        if source.is_wasapi_loopback and hasattr(sd, "WasapiSettings"):
            try:
                return sd.WasapiSettings(loopback=True)
            except TypeError:
                # Older sounddevice/PortAudio without loopback support.
                return None
        return None

    def _find_compatible_config(
        self, source: AudioSource, output_devices: List[int], requested_channels: int
    ) -> Tuple[float, int]:
        channels = min(requested_channels, source.channels)
        if channels < 1:
            raise ValueError("Selected source does not expose any channels.")

        for device_id in output_devices:
            output_info = sd.query_devices(device_id)
            channels = min(channels, int(output_info["max_output_channels"]))
        if channels < 1:
            raise ValueError("One or more selected output devices do not support output channels.")

        extra = self._input_extra_settings(source)
        for samplerate in self._candidate_samplerates(source.samplerate, output_devices):
            try:
                sd.check_input_settings(
                    device=source.index,
                    channels=channels,
                    samplerate=samplerate,
                    dtype="float32",
                    extra_settings=extra,
                )
                for output_device in output_devices:
                    sd.check_output_settings(
                        device=output_device,
                        channels=channels,
                        samplerate=samplerate,
                        dtype="float32",
                    )
                return samplerate, channels
            except Exception:
                continue

        raise RuntimeError(
            "No common audio format found for the selected source and output devices. "
            "Try a different combination."
        )

    def _find_output_config(self, output_devices: List[int], requested_channels: int) -> Tuple[float, int]:
        """Pick a samplerate/channel count every output device accepts. Used for
        file playback, where ffmpeg resamples the file to match (no input device)."""
        channels = requested_channels
        for device_id in output_devices:
            channels = min(channels, int(sd.query_devices(device_id)["max_output_channels"]))
        if channels < 1:
            raise ValueError("One or more selected output devices do not support output channels.")

        preferred = float(sd.query_devices(output_devices[0])["default_samplerate"])
        for samplerate in self._candidate_samplerates(preferred, output_devices):
            try:
                for output_device in output_devices:
                    sd.check_output_settings(
                        device=output_device,
                        channels=channels,
                        samplerate=samplerate,
                        dtype="float32",
                    )
                return samplerate, channels
            except Exception:
                continue

        raise RuntimeError("No common audio format found for the selected output devices.")

    # ----- lifecycle ---------------------------------------------------------

    def is_running(self) -> bool:
        return self._input_stream is not None or self._file_proc is not None

    # ----- system-output locking --------------------------------------------

    def _setup_output_lock(self, source: AudioSource) -> None:
        """Pin the system output to the device we capture, for as long as
        routing runs, then start the watcher that enforces it. Platform-specific:

        - macOS  : switch the system output to the loopback device (BlackHole)
                   and keep it there (BlackHole is silent, so we must switch).
        - Linux  : lock the default sink to the one whose monitor we tap, so a
                   mid-routing sink change does not leave the monitor silent.
        - Windows: no reliable API to set the default playback device without
                   extra COM dependencies, so the output is not locked; see the
                   note in _setup_windows_output_lock.

        Raises RuntimeError on macOS if switching is required but impossible,
        rather than silently routing no audio."""
        if not source.is_system_audio:
            return
        if sys.platform == "darwin":
            self._switch_system_output_to_loopback(source)
        elif sys.platform.startswith("linux") or sys.platform.startswith("freebsd"):
            self._setup_linux_sink_lock(source)
        elif sys.platform.startswith("win"):
            self._setup_windows_output_lock(source)
        self._start_output_lock()

    def _switch_system_output_to_loopback(self, source: AudioSource) -> None:
        """macOS: point the system output at the loopback device (BlackHole) so
        all app/system audio flows into our capture source, and record the
        loopback ID so the watcher can keep the output pinned to it. The
        previous output is saved and restored on stop()."""
        ca, objc_mod = _load_coreaudio()
        if ca is None:
            raise RuntimeError(
                "Cannot switch the macOS system output to the loopback device: "
                "the CoreAudio bindings are unavailable. Install "
                "'pyobjc-framework-CoreAudio' (included in requirements.txt). "
                "In a packaged app, ensure it was bundled."
            )

        loopback_id = _ca_find_device_id_by_name(ca, objc_mod, source.name)
        if loopback_id is None:
            # The capture device exists in PortAudio but not via CoreAudio by
            # this name; leave the output as-is (capture may still be set up).
            return

        try:
            saved = _SavedSystemOutput(
                default_output_id=_ca_get_device_id(ca, ca.kAudioHardwarePropertyDefaultOutputDevice),
                default_system_id=_ca_get_device_id(ca, ca.kAudioHardwarePropertyDefaultSystemOutputDevice),
            )
        except Exception as error:
            raise RuntimeError(f"Could not read the current system output device: {error}")

        # Switch only if we are not already on the loopback device. Either way,
        # remember the loopback ID so the watcher pins the output to it.
        if saved.default_output_id != loopback_id:
            err_output = _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultOutputDevice, loopback_id)
            err_system = _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultSystemOutputDevice, loopback_id)
            if err_output != 0 and err_system != 0:
                raise RuntimeError(
                    "Failed to switch the macOS system output to the loopback device "
                    f"(CoreAudio error {err_output})."
                )
            self._saved_system_output = saved

        self._loopback_device_id = loopback_id

    def _setup_linux_sink_lock(self, source: AudioSource) -> None:
        """Linux: record the sink whose monitor we tap so the watcher can keep
        it as the default sink. Capture is non-intrusive (audio keeps playing on
        that sink), but if the user changes the default sink mid-routing, new
        audio follows the new sink and our monitor goes silent. Pinning the
        default sink back prevents that. No system output is changed up front,
        so nothing needs restoring on stop()."""
        name = source.name
        suffix = ".monitor"
        if name.endswith(suffix):
            self._locked_sink_name = name[: -len(suffix)]
        else:
            # Fall back to the current default sink if the source name is not a
            # plain "<sink>.monitor" (e.g. a differently-named monitor source).
            self._locked_sink_name = self._linux_default_sink()

    def _setup_windows_output_lock(self, source: AudioSource) -> None:
        """Windows: no lock is applied. WASAPI loopback captures the device that
        was default when routing started; if the user changes the default
        playback device mid-routing, apps follow it and our loopback goes
        silent. Forcing the default device back requires the undocumented
        IPolicyConfig COM interface (not available without extra dependencies
        such as pycaw/comtypes), so this is intentionally a no-op. Restart
        routing after switching outputs to re-bind to the new default."""
        return

    def _start_output_lock(self) -> None:
        """Begin enforcing that the system output stays pinned to the device we
        capture while routing. If the user switches the output elsewhere (System
        Settings, menu-bar, Control Center), the watcher snaps it back so the
        capture signal is never lost. No-op when there is nothing to pin (e.g.
        Windows, or no loopback/monitor target found)."""
        if self._output_lock_thread is not None:
            return
        if self._loopback_device_id is None and self._locked_sink_name is None:
            return
        self._output_lock_running.set()
        self._output_lock_thread = threading.Thread(target=self._output_lock_loop, daemon=True)
        self._output_lock_thread.start()

    def _output_lock_loop(self) -> None:
        # Load the macOS CoreAudio bindings once up front; unused on Linux.
        ca = None
        if self._loopback_device_id is not None:
            ca, _ = _load_coreaudio()
            if ca is None:
                return
        # Poll often enough that a manual switch is reverted almost immediately.
        # CoreAudio reads are cheap C calls (~150 ms); the Linux path shells out
        # to pactl, so poll it a little less aggressively (~400 ms).
        interval = 0.15 if self._loopback_device_id is not None else 0.4
        while self._output_lock_running.is_set():
            try:
                if self._loopback_device_id is not None:
                    self._enforce_macos_output(ca)
                elif self._locked_sink_name is not None:
                    self._enforce_linux_sink()
            except Exception:
                pass
            self._output_lock_running.wait(interval)

    def _enforce_macos_output(self, ca) -> None:
        loopback_id = self._loopback_device_id
        if loopback_id is None:
            return
        current = _ca_get_device_id(ca, ca.kAudioHardwarePropertyDefaultOutputDevice)
        if current != loopback_id:
            _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultOutputDevice, loopback_id)
            _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultSystemOutputDevice, loopback_id)

    def _enforce_linux_sink(self) -> None:
        sink = self._locked_sink_name
        if not sink:
            return
        current = self._linux_default_sink()
        if current and current != sink:
            subprocess.run(
                ["pactl", "set-default-sink", sink],
                capture_output=True, text=True, timeout=2.0,
            )

    def _stop_output_lock(self) -> None:
        """Stop enforcing the output lock, releasing the system output so the
        user can freely pick any device again."""
        self._output_lock_running.clear()
        thread = self._output_lock_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._output_lock_thread = None
        self._loopback_device_id = None
        self._locked_sink_name = None

    def _restore_system_output(self) -> None:
        """Restore the macOS system output device saved before routing started."""
        saved = self._saved_system_output
        if saved is None:
            return
        self._saved_system_output = None

        ca, _ = _load_coreaudio()
        if ca is None:
            return
        try:
            _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultOutputDevice, saved.default_output_id)
            _ca_set_device_id(ca, ca.kAudioHardwarePropertyDefaultSystemOutputDevice, saved.default_system_id)
        except Exception:
            pass

    def _start_outputs(
        self, output_devices: List[int], samplerate: float, channels: int, blocksize: int
    ) -> None:
        workers: List[_OutputWorker] = []
        for device_id in output_devices:
            worker = _OutputWorker(
                device_index=device_id,
                channels=channels,
                samplerate=samplerate,
                blocksize=blocksize,
                latency=self._latency,
            )
            worker.start()
            workers.append(worker)

        self._workers = tuple(workers)
        self._routing_active.set()

    def _fanout(self, chunk: np.ndarray, block: bool) -> None:
        """Hand one captured/decoded block to every output device directly.
        `self._workers` is an immutable tuple, so this is safe to call from the
        real-time capture callback without locking."""
        for worker in self._workers:
            worker.push_chunk(chunk, block=block)

    def start(
        self,
        source: AudioSource,
        output_devices: List[int],
        channels: int = 2,
        blocksize: int = 256,
    ) -> None:
        if not output_devices:
            raise ValueError("Please select at least one output device.")
        if self.is_running():
            raise RuntimeError("Audio router is already running.")

        unique_outputs = list(dict.fromkeys(output_devices))
        samplerate, compatible_channels = self._find_compatible_config(
            source=source,
            output_devices=unique_outputs,
            requested_channels=channels,
        )

        self._channels = compatible_channels
        self._samplerate = samplerate
        self._blocksize = blocksize
        self._workers = ()
        self._input_level = 0.0

        try:
            self._setup_output_lock(source)
            self._start_outputs(unique_outputs, samplerate, compatible_channels, blocksize)

            def callback(indata: np.ndarray, _frames: int, _time, _status) -> None:
                chunk = np.array(indata, dtype=np.float32, copy=True)
                if chunk.size:
                    self._input_level = float(np.max(np.abs(chunk)))
                self._fanout(chunk, block=False)

            self._input_stream = sd.InputStream(
                device=source.index,
                channels=compatible_channels,
                samplerate=samplerate,
                blocksize=blocksize,
                dtype="float32",
                callback=callback,
                latency=self._latency,
                extra_settings=self._input_extra_settings(source),
            )
            self._input_stream.start()
        except Exception:
            self.stop()
            raise

    def input_level(self) -> float:
        """Peak amplitude (0..1) of the most recently captured block. 0 while
        idle; stays ~0 if the source is not actually receiving audio."""
        return self._input_level if self.is_running() else 0.0

    def start_file(
        self,
        file_path: str,
        output_devices: List[int],
        channels: int = 2,
        blocksize: int = 512,
        on_finished: Optional[Callable[[], None]] = None,
    ) -> None:
        """Decode a media file (video or audio) with ffmpeg and route its audio,
        paced to real time, to every selected output device. No input device
        is involved — the file itself is the source."""
        if not output_devices:
            raise ValueError("Please select at least one output device.")
        if self.is_running():
            raise RuntimeError("Audio router is already running.")
        if not self.ffmpeg_available():
            raise RuntimeError(self.ffmpeg_missing_hint())
        if not os.path.isfile(file_path):
            raise ValueError(f"File not found: {file_path}")

        unique_outputs = list(dict.fromkeys(output_devices))
        samplerate, compatible_channels = self._find_output_config(unique_outputs, channels)

        self._channels = compatible_channels
        self._samplerate = samplerate
        self._blocksize = blocksize
        self._workers = ()

        try:
            self._start_outputs(unique_outputs, samplerate, compatible_channels, blocksize)

            command = [
                self.ffmpeg_path(),
                "-nostdin",
                "-loglevel", "error",
                "-i", file_path,
                "-vn",
                "-f", "f32le",
                "-acodec", "pcm_f32le",
                "-ac", str(compatible_channels),
                "-ar", str(int(samplerate)),
                "-",
            ]
            self._file_proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self._file_thread = threading.Thread(
                target=self._file_reader_loop,
                args=(compatible_channels, samplerate, on_finished),
                daemon=True,
            )
            self._file_thread.start()
        except Exception:
            self.stop()
            raise

    def _file_reader_loop(
        self, channels: int, samplerate: float, on_finished: Optional[Callable[[], None]]
    ) -> None:
        proc = self._file_proc
        if proc is None or proc.stdout is None:
            return

        read_frames = 1024
        bytes_needed = read_frames * channels * 4
        frames_emitted = 0
        start_time = time.monotonic()
        completed = False

        try:
            while self._routing_active.is_set():
                data = proc.stdout.read(bytes_needed)
                if not data:
                    completed = True
                    break

                samples = np.frombuffer(data, dtype=np.float32)
                usable = (samples.shape[0] // channels) * channels
                if usable == 0:
                    continue
                chunk = samples[:usable].reshape(-1, channels).copy()

                self._fanout(chunk, block=True)
                frames_emitted += chunk.shape[0]

                # Pace decoding to real time so buffers neither starve nor overflow.
                remaining = (start_time + frames_emitted / float(samplerate)) - time.monotonic()
                while remaining > 0 and self._routing_active.is_set():
                    nap = min(0.05, remaining)
                    time.sleep(nap)
                    remaining -= nap
        finally:
            if completed:
                # Let the already-buffered tail drain before signalling completion.
                deadline = time.monotonic() + 5.0
                while self._routing_active.is_set() and time.monotonic() < deadline:
                    if all(worker.pending_frames() == 0 for worker in self._workers):
                        break
                    time.sleep(0.05)
                time.sleep(0.2)
                if on_finished is not None and self._routing_active.is_set():
                    try:
                        on_finished()
                    except Exception:
                        pass

    def stop(self) -> None:
        self._routing_active.clear()

        if self._input_stream is not None:
            self._input_stream.stop()
            self._input_stream.close()
            self._input_stream = None

        if self._file_proc is not None:
            try:
                self._file_proc.terminate()
                self._file_proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._file_proc.kill()
                except Exception:
                    pass
            self._file_proc = None

        if self._file_thread is not None:
            if self._file_thread is not threading.current_thread():
                self._file_thread.join(timeout=1.0)
            self._file_thread = None

        # Both producers (capture callback, file reader) are now stopped, so no
        # one can push to the workers; tear them down and drop the references.
        workers = self._workers
        self._workers = ()
        for worker in workers:
            worker.stop()

        # Release the output lock first, then restore the macOS system output to
        # its pre-routing state so the user can switch devices freely.
        self._stop_output_lock()
        self._restore_system_output()
