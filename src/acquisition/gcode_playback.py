from __future__ import annotations

import html as html_lib
import math
import re
from dataclasses import dataclass

import numpy as np

from .base import SensorFrame, SensorSource


_WORD = re.compile(r"([A-Z])([+-]?(?:\d+\.?\d*|\.\d+))")
_TEXTAREA = re.compile(
    r'aria-label="G-code program">(.*?)</textarea>',
    re.IGNORECASE | re.DOTALL,
)
_M30_BLOCK = re.compile(r"(G21[\s\S]{20,8000}?M30)", re.IGNORECASE)


def extract_gcode(page: str) -> str | None:
    """Pull the NC program out of a ForgeMill (or similar) HTML page."""
    text = html_lib.unescape(page)
    match = _TEXTAREA.search(text)
    if match:
        return match.group(1).strip()
    match = _M30_BLOCK.search(text)
    if match:
        return match.group(1).strip()
    return None


@dataclass
class Segment:
    duration_s: float
    cutting: bool
    spindle: bool
    rpm: float
    feed_mm_min: float
    x: float
    y: float
    z: float
    end_program: bool = False


def _words(line: str) -> dict[str, float]:
    clean = re.sub(r"\([^)]*\)", " ", line)
    clean = re.sub(r";.*", " ", clean)
    found: dict[str, float] = {}
    for letter, number in _WORD.findall(clean.upper()):
        found[letter] = float(number)
    return found


def compile_program(program: str, *, rapid_mm_min: float = 9000.0) -> list[Segment]:
    x = y = z = 0.0
    rpm = 0.0
    feed = 300.0
    spindle = False
    motion = 0
    drill_z: float | None = None
    retract: float | None = None
    segments: list[Segment] = []

    def add_move(nx: float, ny: float, nz: float, *, cutting: bool, feed_now: float) -> None:
        nonlocal x, y, z
        dist = math.sqrt((nx - x) ** 2 + (ny - y) ** 2 + (nz - z) ** 2)
        speed = max(feed_now if cutting else rapid_mm_min, 30.0) / 60.0
        dt = max(dist / speed, 0.04) if dist > 1e-6 else 0.05
        segments.append(
            Segment(dt, cutting and spindle, spindle, rpm, feed_now, nx, ny, nz)
        )
        x, y, z = nx, ny, nz

    for raw in program.splitlines():
        w = _words(raw)
        if not w and "M30" not in raw.upper() and "M5" not in raw.upper() and "M3" not in raw.upper():
            continue
        if "S" in w:
            rpm = w["S"]
        if "F" in w:
            feed = w["F"]
        if "M" in w:
            m = int(w["M"])
            if m == 3:
                spindle = True
            elif m in {5, 2}:
                spindle = False
            elif m == 30:
                spindle = False
                segments.append(Segment(0.2, False, False, 0.0, feed, x, y, z, end_program=True))
                break
        if "G" in w:
            g = int(w["G"])
            if g in {0, 1, 2, 3, 81}:
                motion = g
            elif g == 80:
                motion = 0
                drill_z = None
        nx = w.get("X", x)
        ny = w.get("Y", y)
        nz = w.get("Z", z)
        moved = ("X" in w) or ("Y" in w) or ("Z" in w)
        if not moved:
            continue
        if motion == 0:
            add_move(nx, ny, nz, cutting=False, feed_now=rapid_mm_min)
        elif motion in {1, 2, 3}:
            if motion in {2, 3} and "R" in w:
                radius = abs(w["R"])
                dist = max(0.5 * math.pi * radius, 0.2)
                speed = max(feed, 30.0) / 60.0
                dt = dist / speed
                segments.append(Segment(dt, spindle, spindle, rpm, feed, nx, ny, nz))
                x, y, z = nx, ny, nz
            else:
                add_move(nx, ny, nz, cutting=True, feed_now=feed)
        elif motion == 81:
            if "R" in w:
                retract = w["R"]
            if "Z" in w:
                drill_z = w["Z"]
            plane = retract if retract is not None else z
            depth = drill_z if drill_z is not None else nz
            add_move(nx, ny, plane, cutting=False, feed_now=rapid_mm_min)
            add_move(nx, ny, depth, cutting=True, feed_now=feed)
            add_move(nx, ny, plane, cutting=False, feed_now=rapid_mm_min)

    if not any(seg.end_program for seg in segments):
        segments.append(Segment(0.2, False, False, 0.0, feed, x, y, z, end_program=True))
    return segments


class GCodePlayback:
    """Replay a ForgeMill G-code cycle and halt at M30 / program end."""

    def __init__(self, program: str, sample_rate_hz: float = 2000, window_seconds: float = 0.25) -> None:
        self.segments = compile_program(program)
        if not self.segments:
            raise RuntimeError("No motion found in the ForgeMill G-code program.")
        self.sample_rate_hz = sample_rate_hz
        self.window_seconds = window_seconds
        self.t = 0.0
        self.seg_i = 0
        self.seg_t = 0.0
        self.done = False
        self.stop_reason = ""
        self.feed_override = 1.0
        self._temp = 28.0
        self._vb = 0.02
        self._rng = np.random.default_rng(11)
        self._px = 0.0
        self._py = 0.0
        self._pdx = 0.0
        self._pdy = 0.0
        self._corner = 0.0
        self._ap = 0.4
        self._cut_feed = 280.0
        self._engage = 0.0
        cutter = re.search(r"(\d+(?:\.\d+)?)\s*mm cutter", program, re.I)
        self.tool_diameter_mm = float(cutter.group(1)) if cutter else 6.0
        self.teeth = 2 if self.tool_diameter_mm <= 8 else 4

    def cycle_time_s(self) -> float:
        return float(sum(seg.duration_s for seg in self.segments))

    def request_stop(self, reason: str = "") -> None:
        self.done = True
        self.stop_reason = reason or "operator stop"

    def apply_feed_override(self, factor: float) -> None:
        self.feed_override = float(np.clip(factor, 0.2, 1.5))

    def _current(self) -> Segment:
        return self.segments[min(self.seg_i, len(self.segments) - 1)]

    def step(self) -> SensorFrame:
        if self.done:
            raise RuntimeError(f"Cycle stop: {self.stop_reason or 'ForgeMill program ended (M30).'}")
        dt = self.window_seconds
        remaining = dt
        cutting = False
        rpm = 0.0
        feed_mm_min = 0.0
        x = y = z = 0.0
        while remaining > 1e-9 and not self.done:
            if self.seg_i >= len(self.segments):
                self.done = True
                self.stop_reason = "ForgeMill program ended (M30)."
                break
            seg = self.segments[self.seg_i]
            x, y, z = seg.x, seg.y, seg.z
            rpm = seg.rpm if seg.spindle else 0.0
            feed_mm_min = seg.feed_mm_min * self.feed_override
            cutting = seg.cutting and seg.spindle
            if seg.end_program:
                self.done = True
                self.stop_reason = "ForgeMill program ended (M30)."
                break
            left = max(seg.duration_s / max(self.feed_override, 0.2) - self.seg_t, 0.0)
            take = min(left, remaining)
            self.seg_t += take
            remaining -= take
            if self.seg_t >= seg.duration_s / max(self.feed_override, 0.2) - 1e-9:
                self.seg_i += 1
                self.seg_t = 0.0

        self.t += dt
        if self.done and self.t > 0.3:
            raise RuntimeError(f"Cycle stop: {self.stop_reason}")

        n = max(int(self.sample_rate_hz * self.window_seconds), 64)
        t_abs = self.t + np.arange(n) / self.sample_rate_hz
        tooth = max(rpm, 1.0) / 60.0 * self.teeth
        cut = 1.0 if cutting else 0.08
        dx, dy = x - self._px, y - self._py
        if cutting and (abs(dx) + abs(dy)) > 0.15:
            if (self._pdx * dx + self._pdy * dy) < 0 and (abs(self._pdx) + abs(self._pdy)) > 0.15:
                self._corner = 1.0
            self._pdx, self._pdy = dx, dy
        self._px, self._py = x, y
        self._corner *= 0.82
        if cutting:
            self._ap = max(float(-z), 0.15)
            self._engage = min(1.0, self._engage + dt / 8.0)
        else:
            self._engage = max(0.0, self._engage - dt / 2.5)
        ap = self._ap if cutting else 0.15
        engage = self._engage
        teeth_rpm = max(rpm * self.teeth, 1.0)
        if cutting:
            self._cut_feed = max(feed_mm_min, 30.0)
        feed_for_chip = self._cut_feed if cutting else min(self._cut_feed, 400.0)
        feed_mm_tooth = feed_for_chip / teeth_rpm if rpm > 1 else 0.05
        chatter = float(
            min(
                1.0,
                engage
                * (
                    0.40 * max(ap - 1.4, 0.0)
                    + 0.85 * self._corner * min(ap / 1.3, 1.4)
                    + 0.18 * max(rpm - 5200.0, 0.0) / 2800.0 * min(ap / 1.4, 1.0)
                ),
            )
        )
        load = cut * (0.25 + 0.70 * min(ap / 1.0, 3.2) + 2.4 * min(feed_mm_tooth / 0.08, 2.8)) * (0.35 + 0.65 * engage)
        vibration = (
            (0.12 + 0.16 * ap) * cut * np.sin(2 * np.pi * tooth * t_abs)
            + 0.06 * np.sin(2 * np.pi * 2 * tooth * t_abs)
            + chatter * 1.70 * np.sin(2 * np.pi * tooth * 1.37 * t_abs)
            + (0.04 + 0.22 * load + 0.40 * chatter) * self._rng.normal(0.0, 1.0, n)
        ).astype(np.float32)
        fc_mean = 40.0 + engage * (140.0 * ap + 2600.0 * feed_mm_tooth + 110.0 * chatter)
        force = (
            fc_mean * cut * np.ones(n)
            + (12.0 + 36.0 * ap) * cut * np.sin(2 * np.pi * tooth * t_abs)
            + chatter * 85.0 * np.sin(2 * np.pi * tooth * 1.37 * t_abs)
            + (7.0 + 16.0 * load) * self._rng.normal(0.0, 1.0, n)
        ).astype(np.float32)
        vc = math.pi * (self.tool_diameter_mm / 1000.0) * max(rpm, 0.0)
        power = 160.0 + float(np.mean(np.abs(force))) * (vc / 60.0)
        target_temp = 26.0 + 7.2 * ap + 5.0 * load + 12.0 * chatter
        self._temp += 0.28 * (target_temp - self._temp)
        rate = cut * (1.15 * ap + 20.0 * feed_mm_tooth + 7.0 * chatter + 0.35 * ap * max(rpm, 1.0) / 5000.0)
        self._vb = min(self._vb + rate * dt / 1000.0, 0.32)
        wear_frac = self._vb / 0.30
        ra = (
            0.18
            + 4.2 * feed_mm_tooth
            + 0.24 * ap
            + 0.45 * wear_frac * min(ap / 1.2, 1.5)
            + 0.75 * chatter
        )
        return SensorFrame(
            time_s=self.t,
            vibration=vibration,
            force=force,
            temperature_c=float(self._temp),
            spindle_power_w=float(max(power, 0.0)),
            spindle_current_a=float(max(power / 220.0, 0.0)),
            cutting_speed_m_min=float(vc),
            feed_mm_tooth=float(feed_mm_tooth),
            rpm=float(rpm),
            sample_rate_hz=float(self.sample_rate_hz),
            source_name="forgemill",
            true_ra_um=float(max(ra, 0.2)),
            true_vb_mm=float(self._vb),
            true_wear_rate_um_s=float(rate),
            meta={
                "x": x,
                "y": y,
                "z": z,
                "cutting": cutting,
                "cycle_time_s": self.cycle_time_s(),
                "program_progress": min(self.seg_i / max(len(self.segments), 1), 1.0),
            },
        )


class FileGCodeSource(SensorSource):
    """Replay a named .nc program so the ML heads see that toolpath, feed and rpm."""

    name = "gcode"

    def __init__(
        self,
        program: str,
        sample_rate_hz: float = 2000,
        window_seconds: float = 0.25,
    ) -> None:
        self.program = program
        self.sample_rate_hz = sample_rate_hz
        self.window_seconds = window_seconds
        self._player: GCodePlayback | None = None

    def open(self) -> None:
        self._player = GCodePlayback(
            self.program,
            sample_rate_hz=self.sample_rate_hz,
            window_seconds=self.window_seconds,
        )

    def close(self) -> None:
        self._player = None

    def read_frame(self) -> SensorFrame:
        if self._player is None:
            self.open()
        assert self._player is not None
        return self._player.step()

    def apply_overrides(self, *, feed_mm_tooth: float | None = None, rpm: float | None = None) -> None:
        if self._player is None:
            return
        if feed_mm_tooth is not None:
            self._player.apply_feed_override(min(max(feed_mm_tooth / 0.12, 0.25), 1.2))

    def request_stop(self, reason: str = "") -> None:
        if self._player is not None:
            self._player.request_stop(reason)
