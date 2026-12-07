"""
voice/audio.py — audio devices, microphone capture and playback.

Device detection: scans every input/output device for the configured hint
(`jarvis.audio_device_hint`, e.g. "SoundPeats"), then the fallback hints
(e.g. "Bluetooth"). Windows lists the same headset once per host API
(MME, DirectSound, WASAPI...), so matches are ranked by
`audio.preferred_host_apis`; host APIs in `audio.excluded_host_apis`
(WDM-KS, which can't do blocking reads) are skipped. For output, endpoints containing
`audio.output_preference_keywords` ("Hands-Free", "Headset") win, because a
Bluetooth headset with its mic open only plays audio through its Hands-Free
endpoint. If nothing matches, the Windows default device is used (None).

MicrophoneStream always delivers 16 kHz mono int16 frames. If the device
refuses 16 kHz it is opened at its native rate and resampled.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np
from loguru import logger

from core.config import Config


def _resample(samples: np.ndarray, src_rate: int, dst_rate: int, target_len: int | None = None) -> np.ndarray:
    """Linear-interpolation resample of a 1-D int16/float array."""
    if src_rate == dst_rate and target_len is None:
        return samples
    n_out = target_len or max(1, int(round(len(samples) * dst_rate / src_rate)))
    if len(samples) == 0:
        return np.zeros(n_out, dtype=samples.dtype)
    x_old = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, samples.astype(np.float32)).astype(samples.dtype)


def list_devices() -> list[dict[str, Any]]:
    """Return every audio device with its host API (used by /api/status and troubleshooting)."""
    try:
        import sounddevice as sd

        hostapis = sd.query_hostapis()
        return [
            {
                "index": i,
                "name": d["name"],
                "hostapi": hostapis[d["hostapi"]]["name"],
                "inputs": d["max_input_channels"],
                "outputs": d["max_output_channels"],
                "default_samplerate": d["default_samplerate"],
            }
            for i, d in enumerate(sd.query_devices())
        ]
    except Exception as exc:
        logger.error("Could not list audio devices: {}", exc)
        return []


def find_device(config: Config, kind: str) -> int | None:
    """
    Find the best device index for `kind` ("input" or "output").

    Returns None to mean "use the Windows default device".
    """
    devices = list_devices()
    channel_key = "inputs" if kind == "input" else "outputs"
    excluded_apis = {str(a).lower() for a in (config.get("audio.excluded_host_apis") or [])}
    candidates = [d for d in devices if d[channel_key] > 0 and d["hostapi"].lower() not in excluded_apis]
    hints = [config.get("jarvis.audio_device_hint")] + list(config.get("audio.fallback_hints") or [])
    hints = [str(h).lower() for h in hints if h]
    api_order = [str(a).lower() for a in (config.get("audio.preferred_host_apis") or [])]
    out_keywords = [str(k).lower() for k in (config.get("audio.output_preference_keywords") or [])]

    def rank(dev: dict[str, Any]) -> tuple[int, int]:
        """Lower is better: (output keyword preference, host API preference)."""
        api = dev["hostapi"].lower()
        api_rank = api_order.index(api) if api in api_order else len(api_order)
        keyword_rank = 0
        if kind == "output" and out_keywords:
            keyword_rank = 0 if any(k in dev["name"].lower() for k in out_keywords) else 1
        return keyword_rank, api_rank

    for hint in hints:
        matches = [d for d in candidates if hint in d["name"].lower()]
        if matches:
            best = min(matches, key=rank)
            logger.info("Audio {} device: [{}] {} ({})", kind, best["index"], best["name"], best["hostapi"])
            return int(best["index"])

    logger.warning("No audio {} device matched {}; using the Windows default", kind, hints)
    return None


def find_backup_input(config: Config, exclude: int | None) -> int | None:
    """
    A second microphone for when the main one is silent (audio.backup_input_hints,
    e.g. the laptop's built-in mic array). None = the Windows default input.
    """
    devices = list_devices()
    excluded_apis = {str(a).lower() for a in (config.get("audio.excluded_host_apis") or [])}
    api_order = [str(a).lower() for a in (config.get("audio.preferred_host_apis") or [])]
    skip_name = next((d["name"] for d in devices if d["index"] == exclude), None)
    candidates = [d for d in devices if d["inputs"] > 0 and d["hostapi"].lower() not in excluded_apis
                  and d["index"] != exclude and (skip_name is None or d["name"] != skip_name)]
    for hint in [str(h).lower() for h in (config.get("audio.backup_input_hints") or []) if h]:
        matches = [d for d in candidates if hint in d["name"].lower()]
        if matches:
            api_rank = lambda d: api_order.index(d["hostapi"].lower()) if d["hostapi"].lower() in api_order else 99
            return int(min(matches, key=api_rank)["index"])
    return None


def headset_connected(config: Config) -> bool:
    """
    Is the headset (jarvis.audio_device_hint) connected as an active microphone?
    Asks Windows Core Audio directly (pycaw), so it never disturbs an open mic
    stream the way refreshing PortAudio's device list does.
    """
    hint = str(config.get("jarvis.audio_device_hint") or "").lower()
    if not hint:
        return False
    try:
        import warnings

        import comtypes
        from pycaw.pycaw import AudioUtilities

        try:
            comtypes.CoInitialize()
        except OSError:
            pass  # already initialised on this thread
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # pycaw warns about unreadable properties of some devices
            for device in AudioUtilities.GetAllDevices():
                name = str(getattr(device, "FriendlyName", "") or "").lower()
                capture = str(getattr(device, "id", "")).startswith("{0.0.1.")
                if capture and hint in name and "active" in str(getattr(device, "state", "")).lower():
                    return True
        return False
    except Exception as exc:
        logger.debug("Headset presence check failed: {}", exc)
        return True  # unknown: let the caller try PortAudio


def is_bluetooth(device_name: str) -> bool:
    """True if Windows says the audio device named like `device_name` is a Bluetooth device."""
    try:
        import warnings

        import comtypes
        from pycaw.pycaw import AudioUtilities

        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        want = str(device_name or "").lower().strip()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for device in AudioUtilities.GetAllDevices():
                name = str(getattr(device, "FriendlyName", "") or "").lower()
                # MME names are cut at 31 characters, so compare the shorter one as a prefix
                if name and want and (name.startswith(want) or want.startswith(name)):
                    values = " ".join(str(v) for v in (getattr(device, "properties", {}) or {}).values()).lower()
                    if any(m in values for m in ("bthenum", "bthhfenum", "bthledevice", "bluetooth")):
                        return True
    except Exception as exc:
        logger.debug("Bluetooth check failed for {}: {}", device_name, exc)
    return False


def headset_mic_allowed(config: Config, device_name: str) -> bool:
    """
    voice.headset_mic: "auto" (default) = use a WIRED headset's mic, never a Bluetooth one's;
    "on" = always; "off" = never. A Bluetooth headset can't play stereo and use its mic at once:
    opening its mic switches it to call (hands-free) mode, which silenced the stereo output that
    Netflix, Spotify and JARVIS play to (seen on the SOUNDPEATS C30: everything went quiet).
    """
    mode = str(config.get("voice.headset_mic", "auto")).lower()
    if mode in ("on", "always", "true"):
        return True
    if mode in ("off", "never", "false"):
        return False
    return not is_bluetooth(device_name)


def mic_is_live(device: int | None, sample_rate: int, seconds: float = 0.6) -> bool:
    """Quick probe: does this mic deliver real audio (not pure digital silence)?"""
    try:
        import sounddevice as sd

        try:
            sd.check_input_settings(device=device, channels=1, samplerate=sample_rate, dtype="int16")
            rate = sample_rate
        except Exception:
            rate = int(sd.query_devices(device, "input")["default_samplerate"])
        data = sd.rec(int(seconds * rate), samplerate=rate, channels=1, dtype="int16", device=device)
        sd.wait()
        return float((data == 0).mean()) < 0.9
    except Exception as exc:
        logger.debug("Mic probe failed on device {}: {}", device, exc)
        return False


class _MicChannel:
    """One microphone in a MultiMicStream: a callback stream filling a small frame buffer."""

    def __init__(self, device: int | None, name: str, sample_rate: int, frame_samples: int) -> None:
        """Open the device at 16 kHz (or its native rate, resampled). Raises if it can't open."""
        import collections

        import sounddevice as sd

        self.device, self.name = device, name
        self.frames: "collections.deque[np.ndarray]" = collections.deque(maxlen=25)  # ~2 s
        self.noise = 50.0
        self.last = time.monotonic()
        self.last_sound = time.monotonic()  # last frame that wasn't pure digital silence
        self.headset = False                # the configured headset (it wins while it works)
        try:
            sd.check_input_settings(device=device, channels=1, samplerate=sample_rate, dtype="int16")
            rate = sample_rate
        except Exception:
            rate = int(sd.query_devices(device, "input")["default_samplerate"])
        block = int(round(frame_samples * rate / sample_rate))

        def callback(indata: np.ndarray, _frames: int, _time: Any, _status: Any) -> None:
            """Audio thread: mono, resampled to one 16 kHz frame, queued."""
            mono = indata[:, 0] if indata.ndim > 1 else indata
            if rate != sample_rate:
                mono = _resample(mono, rate, sample_rate, target_len=frame_samples)
            frame = np.array(mono, dtype=np.int16, copy=True)
            self.frames.append(frame)
            self.last = time.monotonic()
            if frame.size and int(np.abs(frame).max()) > 0:
                self.last_sound = self.last

        self.stream = sd.InputStream(device=device, channels=1, samplerate=rate, dtype="int16",
                                     blocksize=block, callback=callback)
        self.stream.start()

    def alive(self) -> bool:
        """False once the device stopped delivering audio (unplugged, Bluetooth dropped)."""
        return time.monotonic() - self.last < 2.0

    def close(self) -> None:
        """Stop the stream."""
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass


class MultiMicStream:
    """
    Listen on every available microphone at once (headset, laptop mic, any other input
    matching audio.multi_mic_hints) and hand the pipeline the frames of the one you're
    speaking into. Each mic's loudness is compared with its OWN background noise, so a
    quiet headset and a hissy laptop mic are judged fairly; the choice is sticky (it only
    moves when another mic is clearly better) so the wake word sees continuous audio.
    Mics that disconnect are dropped; when the headset reconnects it's added back
    (Windows is asked cheaply every voice.multi_mic_check_seconds).
    Same interface as MicrophoneStream: open(), read(), flush(), close(), device.
    """

    def __init__(self, config: Config, sample_rate: int, frame_samples: int) -> None:
        """Remember settings; call open() before read()."""
        self.config = config
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self.channels: list[_MicChannel] = []
        self.active: _MicChannel | None = None
        self._better = 0
        self._next_check = 0.0
        self._headset_seen: bool | None = None
        self.device: int | None = None
        self.generation = 0  # bumps on every re-scan (the pipeline re-picks its speaker then)

    def _candidates(self) -> list[tuple[int | None, str]]:
        """Devices to open: the headset (if connected), then other matching mics (laptop mic ...)."""
        devices = {d["index"]: d["name"] for d in list_devices()}
        picked: list[tuple[int | None, str]] = []
        headset = find_device(self.config, "input") if headset_connected(self.config) else None
        hint = str(self.config.get("jarvis.audio_device_hint") or "").lower()
        if headset is not None and hint and hint in devices.get(headset, "").lower():
            if headset_mic_allowed(self.config, devices[headset]):
                picked.append((headset, devices[headset]))
            else:
                logger.info("Not using the Bluetooth headset's mic ({}): it would switch the headset to call mode and "
                            "mute its music / Netflix / JARVIS audio. Listening through the laptop mic instead.",
                            devices[headset])
                headset = None
        backup = find_backup_input(self.config, headset)
        if backup is not None and all(devices.get(backup) != n for _, n in picked):
            picked.append((backup, devices.get(backup, "")))
        if not picked:
            picked.append((None, "Windows default microphone"))
        return picked

    def open(self) -> None:
        """Open every candidate mic; raises only if none at all can be opened."""
        self.close()
        hint = str(self.config.get("jarvis.audio_device_hint") or "").lower()
        for device, name in self._candidates():
            try:
                channel = _MicChannel(device, name, self.sample_rate, self.frame_samples)
                channel.headset = bool(hint) and hint in name.lower()
                self.channels.append(channel)
            except Exception as exc:
                logger.warning("Microphone '{}' couldn't be opened: {}", name, exc)
        if not self.channels:
            raise RuntimeError("No microphone could be opened")
        self.active = self.channels[0]  # the headset first, when connected
        self.device = self.active.device
        logger.info("Listening on {} microphone(s): {}", len(self.channels), ", ".join(c.name for c in self.channels))

    def maintain(self) -> None:
        """Re-scan when the headset connects or disconnects (cheap Windows check, not every frame)."""
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + float(self.config.get("voice.multi_mic_check_seconds", 10))
        seen = headset_connected(self.config)
        changed = self._headset_seen is not None and seen != self._headset_seen
        self._headset_seen = seen
        dead = [c for c in self.channels if not c.alive()]
        if changed or dead:
            logger.info("Microphones changed ({}); re-scanning", "headset " + ("connected" if seen else "disconnected")
                        if changed else "a mic stopped")
            self.close()
            try:
                import sounddevice as sd

                sd._terminate()  # refresh PortAudio's device list (Bluetooth devices come and go)
                sd._initialize()
            except Exception as exc:
                logger.debug("Audio device refresh failed: {}", exc)
            self.open()
            self.generation += 1

    def read(self) -> np.ndarray:
        """The next frame from the mic you're speaking into (silence if no mic delivers for 1 s)."""
        # The frames handed on come ONLY from the active mic, in order. (Taking whichever mic had a
        # frame first mixed headset and laptop audio frame by frame once a headset was connected,
        # so the wake word models heard garbled speech and never woke.) The other mics are only
        # measured, to decide when to switch.
        if self.active not in self.channels:
            self.active = self.channels[0]
        active = self.active
        deadline = time.monotonic() + 0.3
        while not active.frames:
            if time.monotonic() > deadline:  # the active mic went quiet (dropped): use any live one
                live = next((c for c in self.channels if c.frames), None)
                if live is None:
                    if time.monotonic() > deadline + 0.7:
                        return np.zeros(self.frame_samples, dtype=np.int16)
                    time.sleep(0.005)
                    continue
                active = self.active = live
                self.device = live.device
                logger.debug("Now listening through {} (the other mic stopped)", live.name)
                break
            time.sleep(0.003)
        while len(active.frames) > 12:  # more than ~1 s behind: catch up (rare; avoids gaps normally)
            active.frames.popleft()
        frame = active.frames.popleft()

        if self.config.get("voice.headset_priority", True) and any(c.headset for c in self.channels):
            return self._headset_first(frame)

        scores = {}
        for ch in self.channels:
            if ch is active:
                sample = frame
            else:
                if not ch.frames:
                    continue
                while len(ch.frames) > 1:  # only the newest frame matters for the others
                    ch.frames.popleft()
                sample = ch.frames.popleft()
            rms = float(np.sqrt(np.mean(sample.astype(np.float32) ** 2)))
            if rms < ch.noise * 2.5:
                ch.noise += (rms - ch.noise) * 0.02  # follow each mic's own background level
            scores[ch] = rms / max(ch.noise, 3.0)
        best = max(scores, key=scores.get)
        if best is not active and scores[best] > 3.0 and scores[best] > 2.0 * scores.get(active, 0.0):
            self._better += 1
            if self._better >= 3:  # ~0.25 s of clearly better audio: follow your voice to that mic
                self._better = 0
                self.active = best
                self.device = best.device
                best.frames.clear()  # start that mic's stream fresh, no stale audio
                logger.debug("Now listening through {}", best.name)
        else:
            self._better = 0
        return frame

    def _headset_first(self, frame: np.ndarray) -> np.ndarray:
        """
        voice.headset_priority: while the headset is connected JARVIS listens ONLY through it.
        (Following the loudest mic flipped to the laptop mic every few seconds.) The laptop mic
        stays open as a standby and is used only while the headset sends nothing or pure digital
        silence for voice.dead_mic_seconds; it hands back as soon as the headset works again.
        """
        headset = next(c for c in self.channels if c.headset)
        for ch in self.channels:  # standby mics: keep only their newest frame
            if ch is not self.active:
                while len(ch.frames) > 1:
                    ch.frames.popleft()
        dead_after = float(self.config.get("voice.dead_mic_seconds", 6))
        headset_dead = not headset.alive() or time.monotonic() - headset.last_sound > dead_after
        if self.active is headset and headset_dead:
            backup = next((c for c in self.channels if c is not headset and c.alive()), None)
            if backup is not None:
                logger.info("Headset mic is silent; listening through {} until it works again", backup.name)
                self.active, self.device = backup, backup.device
                backup.frames.clear()
        elif self.active is not headset and not headset_dead:
            logger.info("Headset mic works again; listening through {}", headset.name)
            self.active, self.device = headset, headset.device
            headset.frames.clear()
        return frame

    def flush(self) -> None:
        """Drop buffered audio (e.g. JARVIS's own voice captured while speaking)."""
        for ch in self.channels:
            ch.frames.clear()

    def close(self) -> None:
        """Stop every mic (safe to call repeatedly)."""
        for ch in self.channels:
            ch.close()
        self.channels = []
        self.active = None


class MicrophoneStream:
    """Blocking microphone reader that yields fixed-size 16 kHz mono int16 frames."""

    def __init__(self, device: int | None, sample_rate: int, frame_samples: int) -> None:
        """Remember settings; call open() before read()."""
        self.device = device
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self._stream = None
        self._native_rate = sample_rate
        self._native_block = frame_samples

    def open(self) -> None:
        """Open the input stream at 16 kHz, or at the device's native rate with resampling."""
        import sounddevice as sd

        self.close()
        try:
            sd.check_input_settings(device=self.device, channels=1, samplerate=self.sample_rate, dtype="int16")
            self._native_rate = self.sample_rate
        except Exception:
            info = sd.query_devices(self.device, "input")
            self._native_rate = int(info["default_samplerate"])
            logger.info("Mic does not support {} Hz; capturing at {} Hz and resampling",
                        self.sample_rate, self._native_rate)
        self._native_block = int(round(self.frame_samples * self._native_rate / self.sample_rate))
        self._stream = sd.InputStream(
            device=self.device,
            channels=1,
            samplerate=self._native_rate,
            dtype="int16",
            blocksize=self._native_block,
        )
        self._stream.start()
        logger.info("Microphone stream open (device={}, {} Hz)", self.device, self._native_rate)

    def read(self) -> np.ndarray:
        """Block until one frame is available; return `frame_samples` int16 samples."""
        if self._stream is None:
            raise RuntimeError("Microphone stream is not open")
        data, _overflowed = self._stream.read(self._native_block)
        mono = data[:, 0] if data.ndim > 1 else data
        if self._native_rate != self.sample_rate:
            mono = _resample(mono, self._native_rate, self.sample_rate, target_len=self.frame_samples)
        return mono.astype(np.int16, copy=False)

    def flush(self) -> None:
        """Discard buffered audio (e.g. JARVIS's own voice captured while speaking)."""
        try:
            if self._stream is not None:
                available = self._stream.read_available
                if available > 0:
                    self._stream.read(available)
        except Exception as exc:
            logger.debug("Mic flush failed: {}", exc)

    def close(self) -> None:
        """Stop and close the stream (safe to call repeatedly)."""
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception as exc:
                logger.debug("Mic close failed: {}", exc)
            self._stream = None


def play_audio(samples: np.ndarray, sample_rate: int, device: int | None) -> None:
    """
    Play int16 mono audio and block until finished.

    If the device rejects the sample rate, retries at the device's native
    rate after resampling. Errors are logged, never raised.
    """
    try:
        import sounddevice as sd
    except Exception as exc:
        logger.error("sounddevice unavailable; cannot play audio: {}", exc)
        return
    if samples is None or len(samples) == 0:
        return
    attempts: list[tuple[int | None, bool]] = [(device, False), (device, True)]
    if device is not None:
        attempts += [(None, False), (None, True)]  # last resort: Windows default device
    errors: list[str] = []
    for target, resample in attempts:
        try:
            audio, rate = samples, sample_rate
            if resample:
                rate = int(sd.query_devices(target, "output")["default_samplerate"])
                audio = _resample(samples, sample_rate, rate)
            sd.play(audio, rate, device=target)
            sd.wait()
            if target != device:
                logger.warning("Played on the default output device instead of device {}", device)
            return
        except Exception as exc:
            errors.append(f"device={target} resample={resample}: {exc}")
    logger.error("Audio playback failed: {}", " | ".join(errors))


def stop_playback() -> None:
    """Immediately stop any audio started with play_audio() (thread-safe)."""
    try:
        import sounddevice as sd

        sd.stop()
    except Exception as exc:
        logger.debug("stop_playback failed: {}", exc)


def make_chime(frequency_hz: float, duration_s: float, sample_rate: int) -> np.ndarray:
    """Generate a short soft sine 'listening' chime as int16 samples."""
    t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False)
    envelope = np.minimum(1.0, np.minimum(t, duration_s - t) / (duration_s * 0.25 + 1e-9))
    wave = 0.25 * np.sin(2 * np.pi * frequency_hz * t) * envelope
    return (wave * 32767).astype(np.int16)
