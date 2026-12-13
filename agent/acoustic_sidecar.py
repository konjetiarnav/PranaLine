"""Parallel 2-second rolling PCM acoustic distress sidecar (zero-latency NumPy analyzer)."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np


@dataclass
class DistressSnapshot:
    """Real-time acoustic distress telemetry derived from rolling 2s PCM frames."""

    score: float  # 0.0 - 100.0
    tier: str  # GREEN | AMBER | RED
    energy_score: float
    speech_rate_score: float
    breathing_pause_score: float
    rms_level: float
    spike_ratio: float
    onset_rate_hz: float
    pause_ratio: float
    breath_zcr: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AcousticDistressAnalyzer:
    """
    Lightweight, zero-delay NumPy audio analyzer tapping rolling 2-second PCM16 windows
    in parallel with STT. Computes a 0-100 Distress Score from:
      1. RMS energy & sudden amplitude spikes (vocal agitation / shouting)
      2. Syllable-onset cadence (rapid panicked speech rate)
      3. Abnormal breathing / micro-pause & high-ZCR gasp ratio
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        window_seconds: float = 2.0,
        emit_interval_seconds: float = 0.5,
        amber_threshold: float = 55.0,
        red_threshold: float = 75.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.window_samples = int(sample_rate * window_seconds)
        self.emit_step_samples = int(sample_rate * emit_interval_seconds)
        self.amber_threshold = amber_threshold
        self.red_threshold = red_threshold

        self._buffer: deque[np.ndarray] = deque()
        self._buffered_samples = 0
        self._samples_since_emit = 0
        self._ema_score = 0.0
        self._baseline_rms = 0.015

    def reset(self) -> None:
        self._buffer.clear()
        self._buffered_samples = 0
        self._samples_since_emit = 0
        self._ema_score = 0.0
        self._baseline_rms = 0.015

    def push_pcm16(self, pcm_bytes: bytes, num_channels: int = 1, sample_rate: int | None = None) -> DistressSnapshot | None:
        """
        Ingest raw int16 PCM audio bytes. Returns a DistressSnapshot every `emit_interval_seconds`
        once at least 0.5s of audio is buffered, or None between emit intervals.
        """
        if not pcm_bytes:
            return None

        raw = np.frombuffer(pcm_bytes, dtype=np.int16)
        if raw.size == 0:
            return None
        if num_channels > 1:
            usable = (raw.size // num_channels) * num_channels
            raw = raw[:usable].reshape(-1, num_channels).mean(axis=1)

        if sample_rate and sample_rate != self.sample_rate:
            if sample_rate > self.sample_rate and sample_rate % self.sample_rate == 0:
                step = sample_rate // self.sample_rate
                raw = raw[::step]
            elif raw.size >= 2:
                out_len = max(1, int(round(raw.size * (self.sample_rate / float(sample_rate)))))
                x_old = np.linspace(0.0, 1.0, raw.size, endpoint=False)
                x_new = np.linspace(0.0, 1.0, out_len, endpoint=False)
                raw = np.interp(x_new, x_old, raw.astype(np.float32))

        samples = raw.astype(np.float32) / 32768.0
        self._buffer.append(samples)
        self._buffered_samples += samples.size
        self._samples_since_emit += samples.size

        while self._buffered_samples > self.window_samples and self._buffer:
            head = self._buffer[0]
            excess = self._buffered_samples - self.window_samples
            if head.size <= excess:
                self._buffer.popleft()
                self._buffered_samples -= head.size
            else:
                self._buffer[0] = head[excess:]
                self._buffered_samples -= excess
                break

        min_eval_samples = max(int(self.sample_rate * 0.5), 1)
        if self._buffered_samples < min_eval_samples or self._samples_since_emit < self.emit_step_samples:
            return None

        self._samples_since_emit = 0
        window = np.concatenate(list(self._buffer))
        return self.analyze_window(window, smooth=True)

    def push_frame(self, frame: Any) -> DistressSnapshot | None:
        """Non-blockingly ingest a single LiveKit rtc.AudioFrame (any sample_rate/num_channels) without resampling C++ libs."""
        pcm_data = getattr(frame, "data", None)
        if not pcm_data:
            return None
        return self.push_pcm16(
            bytes(pcm_data),
            num_channels=int(getattr(frame, "num_channels", 1) or 1),
            sample_rate=int(getattr(frame, "sample_rate", self.sample_rate) or self.sample_rate),
        )

    def analyze_window(self, samples: np.ndarray, smooth: bool = False) -> DistressSnapshot:
        """Analyze a float32 [-1, 1] PCM window and return a 0-100 DistressSnapshot."""
        if samples.size < 400:
            return DistressSnapshot(
                score=0.0,
                tier="GREEN",
                energy_score=0.0,
                speech_rate_score=0.0,
                breathing_pause_score=0.0,
                rms_level=0.0,
                spike_ratio=1.0,
                onset_rate_hz=0.0,
                pause_ratio=1.0,
                breath_zcr=0.0,
            )

        # Frame into 25ms chunks (400 samples at 16kHz)
        frame_len = max(1, int(self.sample_rate * 0.025))
        n_frames = samples.size // frame_len
        if n_frames < 4:
            n_frames = 1
            frame_len = samples.size
        framed = samples[: n_frames * frame_len].reshape(n_frames, frame_len)

        frame_rms = np.sqrt(np.mean(framed ** 2, axis=1) + 1e-12)
        overall_rms = float(np.sqrt(np.mean(samples ** 2) + 1e-12))

        # Ignore true dead-line silence while capturing quiet browser WebRTC mic speech (~0.003+)
        if overall_rms < 0.0012:
            score = self._ema_score * 0.7 if smooth else 0.0
            self._ema_score = score
            return DistressSnapshot(
                score=round(score, 1),
                tier="GREEN",
                energy_score=0.0,
                speech_rate_score=0.0,
                breathing_pause_score=0.0,
                rms_level=round(overall_rms, 4),
                spike_ratio=1.0,
                onset_rate_hz=0.0,
                pause_ratio=1.0,
                breath_zcr=0.0,
            )

        # Adapt calm baseline slowly during moderate speech
        if overall_rms < 0.08:
            self._baseline_rms = 0.90 * self._baseline_rms + 0.10 * max(overall_rms, 0.003)

        # 1. Energy & Spikes (0 - 40 pts)
        p95_rms = float(np.percentile(frame_rms, 95))
        median_rms = float(np.median(frame_rms)) + 1e-5
        crest_spike = p95_rms / max(median_rms, 0.003)
        baseline_spike = p95_rms / max(self._baseline_rms, 0.004)
        spike_ratio = max(crest_spike, baseline_spike * 0.85)

        loudness_pts = np.clip((overall_rms - 0.002) / 0.16, 0.0, 1.0) * 20.0
        spike_pts = np.clip((spike_ratio - 1.2) / 2.8, 0.0, 1.0) * 20.0
        energy_score = float(loudness_pts + spike_pts)

        # 2. Speech Rate / Syllable Onset Cadence (0 - 30 pts) with adaptive envelope peak threshold
        noise_floor = max(0.0010, float(np.percentile(frame_rms, 15)))
        active_thresh = max(0.0022, noise_floor * 1.45, float(np.mean(frame_rms)) * 0.72)
        voiced = frame_rms > active_thresh
        # Rising edges (silence/dip -> speech burst) approximate syllable/word onsets
        onsets = int(np.sum((~voiced[:-1]) & voiced[1:])) + (1 if voiced[0] else 0)
        duration_sec = max(samples.size / float(self.sample_rate), 0.25)
        onset_rate_hz = onsets / duration_sec
        speech_rate_score = float(np.clip((onset_rate_hz - 1.2) / 5.0, 0.0, 1.0) * 30.0)

        # 3. Abnormal Breathing / Micro-Pause & High-ZCR Gasp Ratio (0 - 30 pts)
        pause_frames = ~voiced
        pause_ratio = float(np.mean(pause_frames))

        # High-ZCR unvoiced breathy frames (gasping/panting/wheezing): moderate energy, high zero-crossings
        signs = np.signbit(framed)
        frame_zcr = np.mean(signs[:, :-1] != signs[:, 1:], axis=1)
        breath_mask = (frame_rms > 0.0025) & (frame_rms < 0.14) & (frame_zcr > 0.16)
        breath_ratio = float(np.mean(breath_mask))
        mean_breath_zcr = float(np.mean(frame_zcr[breath_mask])) if np.any(breath_mask) else 0.0

        # Abnormal fragmented pauses (many short gasps between 25% and 70% pause ratio with high breath activity)
        fragmented_pause_factor = 1.0 - abs(pause_ratio - 0.45) / 0.45
        fragmented_pause_factor = float(np.clip(fragmented_pause_factor, 0.0, 1.0))
        breathing_pause_score = float(
            np.clip(breath_ratio * 38.0 + (fragmented_pause_factor * 12.0 if onsets >= 4 else 0.0), 0.0, 30.0)
        )

        raw_score = float(np.clip(energy_score + speech_rate_score + breathing_pause_score, 0.0, 100.0))
        if smooth:
            self._ema_score = 0.45 * self._ema_score + 0.55 * raw_score
            final_score = self._ema_score
        else:
            final_score = raw_score

        tier = "RED" if final_score > self.red_threshold else ("AMBER" if final_score >= self.amber_threshold else "GREEN")
        return DistressSnapshot(
            score=round(final_score, 1),
            tier=tier,
            energy_score=round(energy_score, 1),
            speech_rate_score=round(speech_rate_score, 1),
            breathing_pause_score=round(breathing_pause_score, 1),
            rms_level=round(overall_rms, 4),
            spike_ratio=round(spike_ratio, 2),
            onset_rate_hz=round(onset_rate_hz, 2),
            pause_ratio=round(pause_ratio, 2),
            breath_zcr=round(mean_breath_zcr, 3),
        )
