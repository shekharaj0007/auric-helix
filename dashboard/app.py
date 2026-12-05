from __future__ import annotations

import os
import sys
import socket
import time
import urllib.request
from collections import deque
from pathlib import Path

import numpy as np
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.pipeline import infer, load_config, make_source
from src.ml.model import MONITOR
from src.control.supervisor import decide, eta_seconds, limits_from_result
from src.control.stop_log import record_from_result, write_stop_record
from src.control.stop_report import save_stop_pdf
from src.acquisition.cycle_signal import read_cycle_signal
from src.acquisition.bridge_client import bridge_event, bridge_status, mill_base

st.set_page_config(
    page_title="Machining Integrity Monitor",
    page_icon="⬡",
    layout="wide",
    initial_sidebar_state="expanded",
)

PLOT_BG = "#101216"
PAPER = "#101216"
GRID = "#2A2F38"
FONT = "#D6DCE6"
FORGE_URL = "https://temporary-speedy-azure-d4iojfc.vercel.app"
LOCAL_MILL = "http://127.0.0.1:8766/"
# Capture the Render-injected mill URL before the sidebar can overwrite it.
_BOOT_MILL = (os.environ.get("FORGEMILL_URL") or "").strip()


def _on_cloud() -> bool:
    return bool(
        os.environ.get("AURICHELIX_CLOUD")
        or os.environ.get("SPACE_ID")
        or os.environ.get("SPACE_HF_DOMAIN")
        or os.environ.get("RENDER")
        or Path("/mount/src").exists()
        or Path("/home/appuser").exists()
    )


def _loopback_mill(url: str) -> bool:
    u = (url or "").lower()
    return "127.0.0.1" in u or "localhost" in u or "0.0.0.0" in u


def _paired_mill_url() -> str:
    raw = (_BOOT_MILL or os.environ.get("FORGEMILL_URL") or "").strip()
    if not raw or (_on_cloud() and _loopback_mill(raw)):
        return ""
    return raw if raw.endswith("/") else raw + "/"


def _forge_http_url(raw: str | None) -> str:
    paired = _paired_mill_url()
    url = (raw or "").strip()
    if not url or "vercel.app" in url or (_on_cloud() and _loopback_mill(url)):
        url = paired or (LOCAL_MILL if not _on_cloud() else paired)
    if not url:
        return paired or LOCAL_MILL
    return url if url.endswith("/") else url + "/"


def _http_mill_live() -> bool:
    """Local mill, or a Render mill paired with FORGEMILL_URL."""
    return (not _on_cloud()) or bool(_paired_mill_url())


def _show_forgemill_http(url: str) -> None:
    st.caption(f"Mill HTTP `{url}` follows Cycle start / Hold / Stop on this monitor.")
    components.iframe(url, height=380, scrolling=True)


def _http_mill_commands(cfg: dict) -> None:
    mill = bridge_status()
    linked = bool(mill.get("ok"))
    st.markdown("**Mill commands** — after Data source = http, command the mill here")
    if linked:
        st.caption(
            f"HTTP connected · {mill.get('status') or 'idle'} · "
            f"X {_fmt_axis(mill.get('x'))} · Y {_fmt_axis(mill.get('y'))} · Z {_fmt_axis(mill.get('z'))}. "
            f"{mill.get('detail') or ''}"
        )
    else:
        mill_url = mill_base()
        if _on_cloud():
            st.warning(
                f"HTTP mill not connected at `{mill_url}`. "
                "Open the ForgeMill site so it wakes, then press **Refresh**."
            )
            st.link_button("Open ForgeMill", mill_url, width="stretch")
        else:
            st.warning("HTTP mill not connected. Keep `python scripts/cnc_bridge.py` running on :8766.")
        return
    c1, c2, c3 = st.columns(3)
    if c1.button("Cycle start", type="primary", width="stretch", key="http_cycle_start"):
        _start_http_cycle(cfg)
        st.rerun()
    if c2.button("Hold", width="stretch", key="http_hold"):
        bridge_event("want_hold")
        halt_run("operator hold from monitor")
        st.rerun()
    if c3.button("Stop", width="stretch", key="http_stop"):
        bridge_event("want_stop")
        halt_run("operator stop from monitor")
        st.rerun()


def _test_gcode_files() -> list[str]:
    return ["Mill default (physics twin)"] + sorted(p.name for p in (ROOT / "programs").glob("*.nc"))


def _read_test_gcode(name: str) -> str | None:
    if not name or not str(name).endswith(".nc"):
        return None
    path = ROOT / "programs" / name
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _start_http_cycle(cfg: dict) -> None:
    program = _read_test_gcode(str(st.session_state.get("test_gcode") or ""))
    if program:
        cfg["gcode_program"] = program
        try:
            bridge_event("load_gcode", program=program)
        except Exception:
            pass
        _begin_run(cfg)
        try:
            from src.acquisition.gcode_playback import compile_program

            st.session_state.cycle_limit_s = max(
                sum(seg.duration_s for seg in compile_program(program)), 8.0
            )
        except Exception:
            st.session_state.cycle_limit_s = _mill_cycle_seconds()
    else:
        _begin_run(cfg, force_simulator=True)
        st.session_state.cycle_limit_s = _mill_cycle_seconds()
    try:
        bridge_event("want_start", status="CYCLE ON")
    except Exception:
        pass
    st.session_state.cycle_started = True
    st.session_state.stopped = False
    st.session_state.cycle_t0 = time.time()
    st.session_state.stop_xyz = None


def _lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"

CUSTOM_CSS = """
<style>
    .stApp { background: #0B0D10; }
    [data-testid="stHeader"] { background: #0B0D10; }
    [data-testid="stSidebar"] { background: #12151A; }
    .block-container { padding-top: 1.1rem; padding-bottom: 2rem; }
    h1, h2, h3 { font-weight: 600; letter-spacing: 0.01em; }
    div[data-testid="stMetric"] {
        background: #161A20;
        border: 1px solid #2A3038;
        padding: 12px 14px;
        border-radius: 8px;
    }
    .status-ok { color: #3D9A6A; font-weight: 700; font-size: 1.35rem; }
    .status-warn { color: #C48A1A; font-weight: 700; font-size: 1.35rem; }
    .status-stop { color: #C43A3A; font-weight: 700; font-size: 1.35rem; }
    .status-bad { color: #C43A3A; font-weight: 700; font-size: 1.35rem; }
    .alert-red {
        background: #3A1212;
        border: 1px solid #C43A3A;
        color: #F2CACA;
        border-radius: 8px;
        padding: 14px 16px;
        margin: 8px 0 14px 0;
        font-weight: 650;
        font-size: 1.05rem;
    }
    .alert-timer {
        font-size: 1.55rem;
        color: #FF6B6B;
        font-weight: 800;
        letter-spacing: 0.02em;
    }
    .alert-green {
        background: #0F2A1C;
        border: 1px solid #3D9A6A;
        color: #C8F5DC;
        border-radius: 8px;
        padding: 14px 16px;
        margin: 8px 0 14px 0;
        font-weight: 650;
        font-size: 1.05rem;
    }
    .alert-amber {
        background: #2A2210;
        border: 1px solid #C48A1A;
        color: #F3E6B8;
        border-radius: 8px;
        padding: 14px 16px;
        margin: 8px 0 14px 0;
        font-weight: 650;
        font-size: 1.05rem;
    }
    .muted { color: #8B93A1; font-size: 0.86rem; }
    .panel {
        background: #161A20;
        border: 1px solid #2A3038;
        border-radius: 8px;
        padding: 14px 16px;
        margin-bottom: 8px;
    }
    .pdf-box {
        background: #1A1810;
        border: 1px solid #C9A227;
        color: #F3E6B8;
        border-radius: 8px;
        padding: 14px 16px;
        margin: 8px 0 14px 0;
    }
</style>
"""


def _fig_layout(fig: go.Figure, ylabel: str) -> go.Figure:
    fig.update_layout(
        margin=dict(l=40, r=12, t=28, b=36),
        paper_bgcolor=PAPER,
        plot_bgcolor=PLOT_BG,
        font=dict(color=FONT, size=12),
        height=220,
        showlegend=False,
        xaxis=dict(gridcolor=GRID, zeroline=False, title="time (s)"),
        yaxis=dict(gridcolor=GRID, zeroline=False, title=ylabel),
    )
    return fig


def waveform_fig(y: np.ndarray, fs: float, title: str, color: str, ylabel: str) -> go.Figure:
    t = np.arange(len(y)) / max(fs, 1.0)
    fig = go.Figure(go.Scatter(x=t, y=y, mode="lines", line=dict(color=color, width=1.4)))
    fig.update_layout(title=dict(text=title, font=dict(size=13)))
    return _fig_layout(fig, ylabel)


def history_fig(times: list[float], values: list[float], title: str, color: str, ylabel: str, hline=None) -> go.Figure:
    fig = go.Figure(go.Scatter(x=times, y=values, mode="lines", line=dict(color=color, width=2)))
    if hline is not None:
        fig.add_hline(y=hline, line_dash="dot", line_color="#C43A3A", annotation_text="spec")
    fig.update_layout(title=dict(text=title, font=dict(size=13)))
    return _fig_layout(fig, ylabel)


def contrib_fig(contrib: dict[str, float]) -> go.Figure:
    names = list(contrib.keys())
    vals = [contrib[n] for n in names]
    fig = go.Figure(
        go.Bar(
            x=vals,
            y=names,
            orientation="h",
            marker_color=["#6EA8FF", "#C48A1A", "#7A8CA8", "#3D9A6A", "#A78BFA", "#D15A2A", "#8B93A1"][: len(names)],
        )
    )
    fig.update_layout(
        margin=dict(l=10, r=12, t=28, b=24),
        paper_bgcolor=PAPER,
        plot_bgcolor=PLOT_BG,
        font=dict(color=FONT, size=12),
        height=280,
        title=dict(text="Why the model fired (% contribution)", font=dict(size=13)),
        xaxis=dict(gridcolor=GRID, title="contribution (%)"),
        yaxis=dict(autorange="reversed"),
    )
    return fig


def machine_status(
    probability: float,
    degraded: bool,
    regime_id: int,
    stopped: bool = False,
    approaching: bool = False,
) -> tuple[str, str]:
    if stopped:
        if _is_safe_complete():
            return "COMPLETE", "status-ok"
        return "STOPPED", "status-stop"
    if approaching:
        return "RED ALERT", "status-stop"
    if degraded:
        return "SURFACE RISK", "status-bad"
    return "NO PROBLEM", "status-ok"


def _record_is_complete(rec: dict | None = None) -> bool:
    rec = rec or {}
    kind = str(rec.get("stop_kind") or st.session_state.get("stop_kind") or "")
    reason = str(rec.get("reason") or st.session_state.get("stop_reason") or "").lower()
    if kind == "hard_stop" or "hard stop" in reason or "automatic hard" in reason:
        return False
    if kind == "operator" or "operator hold" in reason or "operator stop" in reason:
        return False
    return (
        kind == "complete"
        or "machining complete" in reason
        or "no safety barrier" in reason
        or "m30" in reason
        or "program end" in reason
        or "program complete" in reason
        or reason.startswith("cycle stop")
    )


def _is_safe_complete() -> bool:
    return _record_is_complete()


def _classify_stop(reason: str) -> str:
    text = (reason or "").lower()
    if "hard stop" in text or "automatic hard" in text:
        return "hard_stop"
    if "machining complete" in text or "no safety barrier" in text or "program complete" in text:
        return "complete"
    if text.startswith("cycle stop") and "hard" not in text:
        return "complete"
    if "hold" in text or "operator" in text:
        return "operator"
    return "stop"


def _session_limit_hits() -> list:
    control = st.session_state.get("control") or {}
    limits = control.get("limits") or []
    hits = []
    for lim in limits:
        if not getattr(lim, "enabled", True) or getattr(lim, "key", "") == "risk":
            continue
        value = float(getattr(lim, "value", 0.0) or 0.0)
        stop = float(getattr(lim, "stop_limit", 0.0) or 0.0)
        if stop > 0 and value >= stop:
            hits.append(lim)
    return hits


def _problem_stop_reason() -> str | None:
    """If the live cut is already a problem, return a hard-stop reason instead of 'complete'."""
    hits = _session_limit_hits()
    if hits:
        return "Automatic hard stop: " + "; ".join(
            f"{lim.label} {lim.value:.3g} {lim.unit} reached hard-stop {lim.stop_limit:.3g} {lim.unit}"
            for lim in hits
        )
    alerts = st.session_state.get("alerts") or []
    if alerts:
        worst = max(alerts, key=lambda a: float(a.get("frac") or 0.0))
        return (
            "Automatic hard stop: "
            f"{worst['label']} is at {worst['value']:.3g} "
            f"({worst['frac']:.0%} of hard stop {worst['stop']:.3g})"
        )
    latest = st.session_state.get("latest")
    if latest is not None and getattr(latest, "degraded", False):
        return "Automatic hard stop: surface integrity degraded (Ra or VB over specification)"
    return None


_BARRIER_CAPS = {
    "ra": {"label": "Roughness Ra", "unit": "μm", "fmt": "{:.2f}", "cap": 1.60},
    "vb": {"label": "Flank wear VB", "unit": "mm", "fmt": "{:.3f}", "cap": 0.30},
    "rate": {"label": "Wear rate", "unit": "μm/s", "fmt": "{:.1f}", "cap": 22.0},
    "temp": {"label": "Temperature", "unit": "°C", "fmt": "{:.1f}", "cap": 58.0},
    "vib": {"label": "Vibration RMS", "unit": "g", "fmt": "{:.2f}", "cap": 1.60},
    "force": {"label": "Force RMS", "unit": "N", "fmt": "{:.0f}", "cap": 420.0},
}

_PROGRAM_SAFETY = {
    "Mill default (physics twin)": {
        "regime": "A–B",
        "note": "Built-in twin · 3000 rpm · 0.12 mm/tooth · ap 1 mm.",
        "peaks": {"ra": 0.85, "vb": 0.16, "rate": 9.0, "temp": 42.0, "vib": 0.55, "force": 290.0},
    },
    "01_stable_finish.nc": {
        "regime": "A",
        "note": "Light finish · high rpm · Z = −0.4 mm.",
        "peaks": {"ra": 0.55, "vb": 0.08, "rate": 4.0, "temp": 36.0, "vib": 0.35, "force": 200.0},
    },
    "02_face_rough.nc": {
        "regime": "B",
        "note": "Raster face mill · high MRR · Z = −1.6 mm.",
        "peaks": {"ra": 0.95, "vb": 0.18, "rate": 11.0, "temp": 46.0, "vib": 0.65, "force": 340.0},
    },
    "03_closed_pocket.nc": {
        "regime": "A–B",
        "note": "Pocket + island · medium depth.",
        "peaks": {"ra": 0.80, "vb": 0.14, "rate": 8.0, "temp": 41.0, "vib": 0.50, "force": 280.0},
    },
    "04_deep_slot.nc": {
        "regime": "B–C",
        "note": "Long slot · Z = −3.0 mm · high force.",
        "peaks": {"ra": 1.10, "vb": 0.20, "rate": 13.0, "temp": 50.0, "vib": 0.75, "force": 380.0},
    },
    "05_sharp_corners.nc": {
        "regime": "B–C",
        "note": "Square spiral · many 90° corners · chatter-like vib.",
        "peaks": {"ra": 1.15, "vb": 0.19, "rate": 12.0, "temp": 47.0, "vib": 0.90, "force": 330.0},
    },
    "06_circular_boss.nc": {
        "regime": "A",
        "note": "G2 arc rings · smoother force than sharp corners.",
        "peaks": {"ra": 0.70, "vb": 0.12, "rate": 7.0, "temp": 40.0, "vib": 0.45, "force": 250.0},
    },
    "07_stepdown_rough.nc": {
        "regime": "B",
        "note": "Three Z levels · wear/temp rise with depth.",
        "peaks": {"ra": 1.00, "vb": 0.22, "rate": 12.0, "temp": 49.0, "vib": 0.70, "force": 360.0},
    },
}

_REGIME_MARGIN = {0: 1.00, 1: 1.08, 2: 1.16, 3: 1.22}


def _round_barrier(key: str, value: float) -> float:
    if key == "vb":
        return float(f"{value:.3f}")
    if key in {"ra", "vib"}:
        return float(f"{value:.2f}")
    if key in {"rate", "temp"}:
        return float(f"{value:.1f}")
    return float(f"{value:.0f}")


def recommended_barriers(program_name: str, regime_id: int = 0, live: dict | None = None) -> dict:
    """Desired max / hard stop for a healthy run. A bad cut must still be able to go red."""
    spec = _PROGRAM_SAFETY.get(program_name) or _PROGRAM_SAFETY["Mill default (physics twin)"]
    margin = _REGIME_MARGIN.get(int(regime_id), 1.08)
    rows = {}
    for key, meta in _BARRIER_CAPS.items():
        peak = float(spec["peaks"][key])
        desired = min(peak * 1.12 * margin, meta["cap"] * 0.88)
        hard = min(max(peak * 1.28 * margin, desired * 1.10), meta["cap"])
        if hard <= desired:
            hard = min(desired * 1.12, meta["cap"])
        rows[key] = {
            "label": meta["label"],
            "unit": meta["unit"],
            "fmt": meta["fmt"],
            "desired": _round_barrier(key, desired),
            "hard": _round_barrier(key, hard),
            "typical": _round_barrier(key, peak),
        }
    return {
        "program": program_name,
        "regime": spec["regime"],
        "note": spec["note"],
        "rows": rows,
    }


def _live_peaks_from_history() -> dict | None:
    hist = st.session_state.get("history") or {}
    if not hist.get("t"):
        return None
    peaks = {}
    for key, hist_key in (("ra", "ra"), ("vb", "vb"), ("rate", "rate"), ("temp", "temp"), ("vib", "vib"), ("force", "force")):
        series = list(hist.get(hist_key) or [])
        if series:
            peaks[key] = float(max(series))
    return peaks or None


def _show_safety_barriers(program_name: str, regime_id: int = 0, live_now: dict | None = None) -> None:
    rec = recommended_barriers(program_name, regime_id)
    rows = rec["rows"]
    st.markdown("**Safety barriers for this G-code**")
    st.caption(
        f"{rec['note']} Typical cutting regime **{rec['regime']}**. "
        "These values keep a *healthy* pass green. A rough / deep / chatter cut must still go "
        "**RED ALERT** and hard-stop if a live value crosses Desired max / Hard stop. "
        "Software Hold is not a certified e-stop."
    )
    table = {
        "Parameter": [rows[k]["label"] for k in _BARRIER_CAPS],
        "Typical for this code": [rows[k]["fmt"].format(rows[k]["typical"]) + " " + rows[k]["unit"] for k in _BARRIER_CAPS],
        "Set Desired max": [rows[k]["fmt"].format(rows[k]["desired"]) + " " + rows[k]["unit"] for k in _BARRIER_CAPS],
        "Set Hard stop": [rows[k]["fmt"].format(rows[k]["hard"]) + " " + rows[k]["unit"] for k in _BARRIER_CAPS],
    }
    if live_now:
        table["Now"] = [
            "—"
            if live_now.get(k) is None
            else rows[k]["fmt"].format(float(live_now[k])) + " " + rows[k]["unit"]
            for k in _BARRIER_CAPS
        ]
    st.table(table)
    if st.button("Apply these barriers (stay green)", type="primary", width="stretch", key="apply_green_barriers_btn"):
        st.session_state.pending_barriers = {
            k: {"desired": rows[k]["desired"], "hard": rows[k]["hard"]} for k in _BARRIER_CAPS
        }
        st.session_state.apply_green_barriers = True
        st.rerun()


def _begin_run(cfg: dict, *, force_simulator: bool = False) -> None:
    source_name = "simulator"
    try:
        if force_simulator:
            cfg = {**cfg, "acquisition": {**cfg["acquisition"], "source": "simulator"}}
        source_name = cfg["acquisition"].get("source", "simulator")
        if st.session_state.source is not None:
            try:
                st.session_state.source.close()
            except Exception:
                pass
            st.session_state.source = None
        st.session_state.source = make_source(cfg)
        st.session_state.source.open()
        for key in st.session_state.history:
            st.session_state.history[key].clear()
        st.session_state.latest = None
        st.session_state.error = None
        st.session_state.control = None
        st.session_state.last_override_t = -999.0
        st.session_state.stopped = False
        st.session_state.ra_eta_s = None
        st.session_state.ra_alert = False
        st.session_state.alerts = []
        st.session_state.soonest_eta_s = None
        st.session_state.stop_reason = ""
        st.session_state.override_count = 0
        st.session_state.cycle_started = False
        st.session_state.stop_kind = ""
        st.session_state.running = True
    except Exception as exc:  # noqa: BLE001
        st.session_state.running = False
        st.session_state.source = None
        st.session_state.error = f"Could not start ({source_name}): {exc}"


def _refresh_button(key: str) -> None:
    if st.button("Refresh", width="stretch", key=key):
        st.rerun()


def _apply_manual_readings(
    result,
    *,
    use_manual: bool,
    ra: float | None,
    vb: float | None,
    rate: float | None,
    temp: float | None,
    vib: float | None,
    force: float | None,
    ra_spec_um: float,
):
    if not use_manual:
        return result
    frame = result.frame
    tool = result.forecast.tool
    feat = result.features
    if ra is not None:
        frame.true_ra_um = ra
    if vb is not None:
        frame.true_vb_mm = vb
        tool.vb_mm = vb
        tool.tool_health_pct = float(max(0.0, min(100.0, 100.0 * (1.0 - vb / 0.30))))
        if vb < 0.15:
            tool.stage = "early"
        elif vb < 0.25:
            tool.stage = "mid-life"
        else:
            tool.stage = "worn"
    if rate is not None:
        frame.true_wear_rate_um_s = rate
        tool.wear_rate_um_s = rate
        tool.wear_rate_um_min = rate * 60.0
    if temp is not None:
        frame.temperature_c = temp
        tool.temperature_c = temp
        feat.temperature_c = temp
    if vib is not None:
        feat.vib_rms = vib
    if force is not None:
        feat.force_rms = force
    ra_now = frame.true_ra_um if frame.true_ra_um is not None else result.forecast.predicted_ra_um
    result.degraded = ra_now >= ra_spec_um or tool.vb_mm >= 0.30
    return result


def _fmt_axis(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.3f} mm"
    except (TypeError, ValueError):
        return "—"


def _looks_origin(xyz: dict) -> bool:
    try:
        x = float(xyz.get("x"))
        y = float(xyz.get("y"))
        z = float(xyz.get("z") or 0)
    except (TypeError, ValueError):
        return False
    return abs(x) < 0.05 and abs(y) < 0.05 and z >= 0


def _update_mill_xyz() -> dict:
    pose = bridge_status()
    xyz = {"x": pose.get("x"), "y": pose.get("y"), "z": pose.get("z"), "frozen": bool(pose.get("frozen"))}
    status = str(pose.get("status") or "").upper()
    if xyz["x"] is not None or xyz["y"] is not None or xyz["z"] is not None:
        if not (st.session_state.get("stopped") and _looks_origin(xyz) and st.session_state.get("stop_xyz")):
            st.session_state.mill_xyz = xyz
        held = xyz.get("frozen") or status in {"HOLD", "FEED HOLD"}
        if held and not _looks_origin(xyz):
            st.session_state.stop_xyz = dict(xyz)
    return xyz


def _show_mill_xyz() -> None:
    live = _update_mill_xyz()
    held = st.session_state.get("stop_xyz") if st.session_state.get("stopped") else None
    src = held or live or st.session_state.get("mill_xyz") or {}
    c1, c2, c3 = st.columns(3)
    c1.metric("CNC X", _fmt_axis(src.get("x")), "from ForgeMill DRO")
    c2.metric("CNC Y", _fmt_axis(src.get("y")), "from ForgeMill DRO")
    c3.metric("CNC Z", _fmt_axis(src.get("z")), "from ForgeMill DRO")
    if st.session_state.get("stopped"):
        rec = st.session_state.get("stop_record") or {}
        st.caption(
            "Tool held at this coordinate (not sent home). "
            f"Logged to data/stop_log.jsonl · {rec.get('reason', '')}"
        )
    else:
        st.caption("Live tool position from the CNC DRO. On Hold/hard-stop this pose is frozen and logged.")


def _show_texture(result) -> None:
    tex = getattr(result.forecast, "texture", None)
    if tex is None:
        return
    st.markdown("**Predicted surface texture (more than Ra)**")
    a, b, c, d, e, f = st.columns(6)
    a.metric("Ra (mean)", f"{tex.ra_um:.2f} μm", "integrity proxy")
    b.metric("Rq (RMS)", f"{tex.rq_um:.2f} μm", "ISO RMS roughness")
    c.metric("Rz (peaks)", f"{tex.rz_um:.2f} μm", "ten-point height")
    d.metric("Rt (total)", f"{tex.rt_um:.2f} μm", "max peak-to-valley")
    e.metric("Chatter freq.", f"{tex.chatter_hz:.0f} Hz", "dominant unstable line")
    f.metric("Form / waviness", f"{tex.form_error_um:.2f} μm", "chatter-driven extra")


def _limits_rows_for_pdf(limits) -> list[list[str]]:
    rows: list[list[str]] = []
    for lim in limits or []:
        if not getattr(lim, "enabled", True):
            continue
        value = float(lim.value)
        stop = float(lim.stop_limit)
        if value >= stop:
            state = "TRIPPED"
        elif stop > 0 and value >= 0.85 * stop:
            state = "NEAR"
        else:
            state = "OK"
        rows.append(
            [
                f"{lim.label} ({lim.unit})",
                f"{value:.3g}",
                f"{float(lim.setpoint):.3g}",
                f"{stop:.3g}",
                state,
            ]
        )
    return rows


def _write_stop_pdf(record: dict | None) -> None:
    rec = dict(record or {})
    if not rec.get("reason"):
        rec["reason"] = st.session_state.get("stop_reason") or "programme stopped"
    extra = {
        "limits": rec.get("limits") or [],
        "contributions": rec.get("contributions") or {},
        "recommendation": rec.get("recommendation"),
    }
    try:
        path, pdf = save_stop_pdf(rec, extra)
        st.session_state.stop_pdf_bytes = pdf
        st.session_state.stop_pdf_name = path.name
        st.session_state.stop_pdf_path = str(path)
        st.session_state.stop_pdf_lang = "complete" if _record_is_complete(rec) else "incident"
    except Exception:
        st.session_state.stop_pdf_bytes = None
        st.session_state.stop_pdf_name = None
        st.session_state.stop_pdf_path = None


def _show_stop_record() -> None:
    rec = st.session_state.get("stop_record")
    if not rec:
        return
    if not rec.get("stop_kind"):
        rec["stop_kind"] = st.session_state.get("stop_kind") or _classify_stop(str(rec.get("reason") or ""))
    clean = _record_is_complete(rec) or _is_safe_complete()
    if clean:
        rec["stop_kind"] = rec.get("stop_kind") or "complete"
    lang = "complete" if clean else "incident"
    if not st.session_state.get("stop_pdf_bytes") or st.session_state.get("stop_pdf_lang") != lang:
        _write_stop_pdf(rec)
    pdf_bytes = st.session_state.get("stop_pdf_bytes")
    pdf_name = st.session_state.get("stop_pdf_name") or ("cycle_complete.pdf" if clean else "stop_report.pdf")
    if clean:
        st.markdown(
            "<div class='pdf-box'><b>Cycle-completion PDF is ready</b><br>"
            "Machining finished without any problems. This is not a stop incident. "
            "Download the sheet for the end-of-cut pose and the predicted values. "
            "A copy is also saved under data/stop_reports/.</div>",
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            "<div class='pdf-box'><b>Stop-incident PDF is ready</b><br>"
            "Download it for the problems that stopped the programme, the measured parameters at that instant, "
            "and the measures that can be taken. A copy is also saved under data/stop_reports/.</div>",
            unsafe_allow_html=True,
        )
    if pdf_bytes:
        st.download_button(
            "Download cycle-completion PDF" if clean else "Download stop-incident PDF",
            data=pdf_bytes,
            file_name=pdf_name,
            mime="application/pdf",
            width="stretch",
            key="dl_stop_pdf",
        )
        path = st.session_state.get("stop_pdf_path")
        if path:
            st.caption(f"Also written to `{path}`")
    else:
        st.warning(
            "The completion PDF could not be built. The table below is still the logged snapshot."
            if clean
            else "The stop PDF could not be built. The table below is still the logged snapshot."
        )
    st.markdown("**End-of-cut coordinate record**" if clean else "**Stop coordinate record**")
    st.table(
        {
            "Quantity": [
                "X", "Y", "Z", "Cut time", "Spindle", "Feed", "Regime",
                "Ra", "Rq", "Rz", "Rt", "VB", "Wear rate", "Temperature", "Risk",
            ],
            "Value": [
                _fmt_axis(rec.get("x_mm")),
                _fmt_axis(rec.get("y_mm")),
                _fmt_axis(rec.get("z_mm")),
                f"{rec.get('time_s') or 0:.1f} s",
                f"{rec.get('rpm') or 0:.0f} r/min",
                f"{rec.get('feed_mm_tooth') or 0:.3f} mm/tooth",
                rec.get("regime") or "—",
                f"{rec.get('ra_um') or 0:.2f} μm",
                f"{rec.get('rq_um') or 0:.2f} μm",
                f"{rec.get('rz_um') or 0:.2f} μm",
                f"{rec.get('rt_um') or 0:.2f} μm",
                f"{rec.get('vb_mm') or 0:.3f} mm",
                f"{rec.get('wear_rate_um_s') or 0:.2f} μm/s",
                f"{rec.get('temperature_c') or 0:.1f} °C",
                f"{100.0 * (rec.get('risk') or 0):.0f} %",
            ],
        }
    )


def _fmt_eta(eta_s: float | None) -> str:
    if eta_s is None:
        return "—"
    if eta_s <= 0:
        return "now"
    if eta_s < 10:
        return f"{eta_s:.1f} s"
    return f"{eta_s:.0f} s"


def halt_run(reason: str, *, freeze_mill: bool = True) -> None:
    live = st.session_state.get("mill_xyz") or {}
    pose = bridge_status()
    xyz = {
        "x": pose.get("x") if pose.get("x") is not None else live.get("x"),
        "y": pose.get("y") if pose.get("y") is not None else live.get("y"),
        "z": pose.get("z") if pose.get("z") is not None else live.get("z"),
    }
    st.session_state.mill_xyz = xyz
    if xyz.get("x") is not None or xyz.get("y") is not None or xyz.get("z") is not None:
        if not _looks_origin(xyz) or not st.session_state.get("stop_xyz"):
            st.session_state.stop_xyz = dict(xyz)
    latest = st.session_state.get("latest")
    rec = {"reason": reason, "x_mm": xyz.get("x"), "y_mm": xyz.get("y"), "z_mm": xyz.get("z")}
    if latest is not None:
        try:
            rec = record_from_result(latest, xyz, reason)
        except Exception:
            rec = {"reason": reason, "x_mm": xyz.get("x"), "y_mm": xyz.get("y"), "z_mm": xyz.get("z")}
    control = st.session_state.get("control") or {}
    limits = control.get("limits") if isinstance(control, dict) else None
    if limits:
        rec["limits"] = _limits_rows_for_pdf(limits)
    rec["stop_kind"] = _classify_stop(reason)
    try:
        rec = write_stop_record(rec)
    except Exception:
        pass
    st.session_state.stop_record = rec
    st.session_state.stop_kind = rec.get("stop_kind") or _classify_stop(reason)
    st.session_state.stop_reason = reason
    _write_stop_pdf(rec)
    if st.session_state.source is not None:
        try:
            st.session_state.source.request_stop(reason)
        except Exception:
            pass
        try:
            st.session_state.source.close()
        except Exception:
            pass
        st.session_state.source = None
    if freeze_mill:
        try:
            bridge_event("want_hold")
        except Exception:
            pass
    st.session_state.running = False
    st.session_state.stopped = True
    st.session_state.stop_reason = reason
    st.session_state.stop_kind = _classify_stop(reason)


def _mill_cycle_seconds() -> float:
    return 35.0


def _follow_cycle_start(cfg: dict, source_choice: str) -> None:
    """Start/stop the local simulator with Cycle start / program end on the CNC laptop."""
    if source_choice == "serial":
        return
    mill = bridge_status()
    sig = read_cycle_signal(str(cfg["acquisition"].get("http_url") or FORGE_URL))
    now = bool(sig.get("ok") and sig.get("running")) or bool(mill.get("want_start"))
    prev = bool(st.session_state.get("cycle_sig_running"))
    if now:
        st.session_state.cycle_last_run_t = time.time()
    if now and not prev and not st.session_state.running:
        program = _read_test_gcode(str(st.session_state.get("test_gcode") or ""))
        if program:
            cfg["gcode_program"] = program
            _begin_run(cfg)
        else:
            _begin_run(cfg, force_simulator=True)
        st.session_state.cycle_started = True
        st.session_state.stopped = False
        st.session_state.stop_kind = ""
        st.session_state.cycle_t0 = time.time()
        st.session_state.cycle_limit_s = _mill_cycle_seconds()
        st.session_state.stop_xyz = None
    elif st.session_state.get("cycle_started") and st.session_state.running:
        t0 = st.session_state.get("cycle_t0")
        elapsed = (time.time() - float(t0)) if t0 else 0.0
        limit = float(st.session_state.get("cycle_limit_s") or 35.0)
        mill_really_ran = elapsed >= 12.0
        pose = st.session_state.get("mill_xyz") or {}
        if not _looks_origin(pose):
            mill_really_ran = True
        src_name = getattr(st.session_state.source, "name", "")
        timed_out = src_name not in {"simulator"} and mill_really_ran and elapsed >= (limit + 2.0)
        mill_off = (
            mill_really_ran
            and (not now)
            and (not mill.get("want_start"))
            and elapsed >= 12.0
        )
        if mill_off or timed_out:
            problem = _problem_stop_reason()
            if problem:
                halt_run(problem)
                st.session_state.cycle_started = False
            elif src_name == "simulator":
                # Physics twin must keep running so wear/Ra can still raise RED ALERT / hard-stop.
                pass
            else:
                halt_run("Machining complete on CNC — no safety barrier was crossed", freeze_mill=False)
                st.session_state.cycle_started = False
    st.session_state.cycle_sig_running = now


def init_state() -> None:
    defaults = {
        "running": False,
        "source": None,
        "history": {
            "t": deque(maxlen=180),
            "p": deque(maxlen=180),
            "ra": deque(maxlen=180),
            "vib": deque(maxlen=180),
            "force": deque(maxlen=180),
            "power": deque(maxlen=180),
            "temp": deque(maxlen=180),
            "vb": deque(maxlen=180),
            "rate": deque(maxlen=180),
            "health": deque(maxlen=180),
            "feed": deque(maxlen=180),
            "rpm": deque(maxlen=180),
        },
        "latest": None,
        "error": None,
        "control": None,
        "last_override_t": -999.0,
        "stopped": False,
        "ra_eta_s": None,
        "ra_alert": False,
        "alerts": [],
        "soonest_eta_s": None,
        "stop_reason": "",
        "override_count": 0,
        "cycle_started": False,
        "cycle_sig_running": False,
        "cycle_last_run_t": None,
        "mill_xyz": {"x": None, "y": None, "z": None},
        "stop_xyz": None,
        "stop_record": None,
        "stop_pdf_bytes": None,
        "stop_pdf_name": None,
        "stop_pdf_path": None,
        "apply_green_barriers": False,
        "pending_barriers": None,
        "stop_kind": "",
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def main() -> None:
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)
    init_state()
    if st.session_state.get("apply_green_barriers"):
        pending = st.session_state.get("pending_barriers") or {}
        for key, pair in pending.items():
            st.session_state[f"{key}_set"] = pair["desired"]
            st.session_state[f"{key}_hard"] = pair["hard"]
        st.session_state.apply_green_barriers = False
        st.session_state.pending_barriers = None
    cfg = load_config(str(ROOT / "config.yaml"))
    if not MONITOR.is_ready():
        with st.spinner("Training GMM + wear/temperature models on simulated milling runs..."):
            MONITOR.ensure_trained(
                ra_spec_um=float(cfg["process"]["ra_spec_um"]),
                horizon_s=float(cfg["dashboard"]["horizon_seconds"]),
            )

    st.sidebar.markdown("### Page")
    _refresh_button("refresh_sidebar")
    st.sidebar.caption("Reloads this monitor immediately.")

    st.sidebar.markdown("### Machine link")
    source_options = ["simulator", "serial", "http"]
    default_source = cfg["acquisition"].get("source", "simulator")
    if _on_cloud() and not _http_mill_live():
        default_source = "simulator"
    elif _http_mill_live() and _paired_mill_url():
        default_source = "http"
    source_choice = st.sidebar.selectbox(
        "Data source",
        source_options,
        index=source_options.index(default_source) if default_source in source_options else 0,
        key="data_source_restore",
        help="http = ForgeMill hooked mill (HTTP). simulator = built-in twin. serial = Arduino.",
    )
    if _on_cloud() and source_choice == "http" and not _http_mill_live():
        st.sidebar.caption("Cloud host has no mill URL — set FORGEMILL_URL or keep simulator.")
    com_port = st.sidebar.text_input("Serial port", cfg["acquisition"].get("serial_port", "COM3"))
    baud = st.sidebar.number_input("Baud rate", value=int(cfg["acquisition"].get("serial_baud", 115200)), step=100)
    paired_mill = _paired_mill_url()
    if paired_mill:
        prev_url = str(st.session_state.get("cnc_url_restore") or "")
        if not prev_url or _loopback_mill(prev_url):
            st.session_state.cnc_url_restore = paired_mill
    http_url = st.sidebar.text_input(
        "ForgeMill HTTP URL",
        _forge_http_url(cfg["acquisition"].get("http_url")),
        key="cnc_url_restore",
        help="Hooked mill URL. On Render this is the live ForgeMill service, not localhost.",
    )
    http_url = _forge_http_url(http_url)
    if http_url and not (_on_cloud() and _loopback_mill(http_url)):
        os.environ["FORGEMILL_URL"] = http_url.rstrip("/")
    elif paired_mill:
        os.environ["FORGEMILL_URL"] = paired_mill.rstrip("/")
    st.sidebar.selectbox(
        "Test G-code (ML)",
        _test_gcode_files(),
        key="test_gcode",
        help="Pick a different NC program, then Cycle start. ForgeMill and the ML twin both follow that toolpath.",
    )
    st.sidebar.caption("Programs are in the `programs/` folder. Default = built-in physics twin.")

    st.sidebar.markdown("### Manual settings")
    st.sidebar.caption("Type the process values and the limits you want. All of these are used — there is no extra “use this limit” switch.")
    cfg["process"]["material"] = st.sidebar.text_input("Material", str(cfg["process"].get("material", "Al6061")))
    cfg["process"]["tool_diameter_mm"] = st.sidebar.number_input(
        "Tool diameter (mm)", value=float(cfg["process"].get("tool_diameter_mm", 10)), format="%.2f"
    )
    cfg["process"]["teeth"] = int(
        st.sidebar.number_input("Flutes / teeth", value=int(cfg["process"].get("teeth", 4)), min_value=1, step=1)
    )
    cfg["process"]["depth_of_cut_mm"] = st.sidebar.number_input(
        "Depth of cut (mm)", value=float(cfg["process"].get("depth_of_cut_mm", 1.0)), format="%.2f"
    )
    cfg["process"]["spindle_rpm"] = st.sidebar.number_input(
        "Spindle speed (rpm)", value=float(cfg["process"]["spindle_rpm"])
    )
    cfg["process"]["feed_mm_per_tooth"] = st.sidebar.number_input(
        "Feed (mm/tooth)", value=float(cfg["process"]["feed_mm_per_tooth"]), format="%.3f"
    )
    horizon = st.sidebar.slider("Warning horizon (s)", 10, 60, int(cfg["dashboard"]["horizon_seconds"]))

    st.sidebar.markdown("#### Limits you type")
    st.sidebar.caption(
        "Desired max = keep the cut below this. Hard stop = machine stops at this value. "
        "Degradation probability is shown on the dashboard only — it does not stop the run."
    )

    def _manual_limit(label: str, key: str, desired: float, hard: float, fmt: str) -> tuple[float, float]:
        st.sidebar.markdown(f"**{label}**")
        c1, c2 = st.sidebar.columns(2)
        with c1:
            setpoint = st.number_input("Desired max", value=desired, format=fmt, key=f"{key}_set")
        with c2:
            stop_lim = st.number_input("Hard stop", value=hard, format=fmt, key=f"{key}_hard")
        return float(setpoint), float(stop_lim)

    ra_spec_default = float(cfg["process"]["ra_spec_um"])
    ra_set, ra_hard = _manual_limit("Roughness Ra (μm)", "ra", ra_spec_default, ra_spec_default, "%.2f")
    vb_set, vb_hard = _manual_limit("Flank wear VB (mm)", "vb", 0.25, 0.30, "%.3f")
    rate_set, rate_hard = _manual_limit("Wear rate (μm/s)", "rate", 14.0, 22.0, "%.1f")
    temp_set, temp_hard = _manual_limit("Temperature (°C)", "temp", 48.0, 58.0, "%.1f")
    vib_set, vib_hard = _manual_limit("Vibration RMS (g)", "vib", 0.9, 1.6, "%.2f")
    force_set, force_hard = _manual_limit("Force RMS (N)", "force", 320.0, 420.0, "%.0f")
    ra_on = vb_on = rate_on = temp_on = vib_on = force_on = True
    ra_estop = vb_estop = rate_estop = temp_estop = vib_estop = force_estop = True
    risk_on = False
    risk_estop = False
    risk_set, risk_hard = 70.0, 90.0
    ra_spec = ra_set

    st.sidebar.markdown("#### My measured values")
    st.sidebar.caption("Turn this on to type lab / manual readings. Those numbers replace the live simulator for stop and display.")
    use_manual_readings = st.sidebar.checkbox("Use my measured values", value=False, key="use_manual_readings")
    ra_manual = vb_manual = rate_manual = temp_manual = vib_manual = force_manual = None
    if use_manual_readings:
        ra_manual = float(st.sidebar.number_input("Measured Ra (μm)", value=1.20, format="%.2f", key="manual_ra"))
        vb_manual = float(st.sidebar.number_input("Measured VB (mm)", value=0.12, format="%.3f", key="manual_vb"))
        rate_manual = float(st.sidebar.number_input("Measured wear rate (μm/s)", value=8.0, format="%.2f", key="manual_rate"))
        temp_manual = float(st.sidebar.number_input("Measured temperature (°C)", value=36.0, format="%.1f", key="manual_temp"))
        vib_manual = float(st.sidebar.number_input("Measured vibration RMS (g)", value=0.40, format="%.2f", key="manual_vib"))
        force_manual = float(st.sidebar.number_input("Measured force RMS (N)", value=220.0, format="%.0f", key="manual_force"))

    cfg["acquisition"]["source"] = source_choice
    cfg["acquisition"]["serial_port"] = com_port
    cfg["acquisition"]["serial_baud"] = int(baud)
    cfg["acquisition"]["http_url"] = http_url
    cfg["process"]["ra_spec_um"] = ra_spec

    cols = st.sidebar.columns(2)
    if cols[0].button("Start run", type="primary", width="stretch"):
        if source_choice == "http" and _http_mill_live():
            _start_http_cycle(cfg)
        else:
            _begin_run(cfg)
    if cols[1].button("Stop", width="stretch"):
        if source_choice == "http" and _http_mill_live():
            bridge_event("want_stop")
        halt_run("operator stop")

    shown_source = (
        "simulator (Cycle start)"
        if st.session_state.get("cycle_started") or (
            st.session_state.running
            and st.session_state.source is not None
            and getattr(st.session_state.source, "name", "") == "simulator"
        )
        else source_choice
    )
    st.markdown(
        f"<div class='muted'>CNC milling integrity monitor · {cfg['process']['material']} · "
        f"{cfg['process']['operation'].replace('_', ' ')} · source: <b>{shown_source}</b></div>",
        unsafe_allow_html=True,
    )
    title_l, title_r = st.columns([2.6, 1.4])
    with title_l:
        st.title("Early surface-integrity warning")
    with title_r:
        st.write("")
        _refresh_button("refresh_main")
        if source_choice != "http":
            if not st.session_state.running:
                if st.button("▶ Start run", width="stretch", key="main_start"):
                    _begin_run(cfg)
                if st.button("Start simulator", width="stretch", key="main_sim_start"):
                    _begin_run(cfg, force_simulator=True)
            else:
                if st.button("■ Stop", width="stretch", key="main_stop"):
                    halt_run("operator stop")

    mill_http = source_choice == "http" and _http_mill_live()
    if mill_http:
        st.caption(
            "Data source is **http**. Give Cycle start / Hold / Stop **on this monitor**. "
            "The signal dashboard below is the integrity monitor (Ra, wear, temperature, vibration, hard-stop)."
        )
        _http_mill_commands(cfg)
        with st.expander("ForgeMill machine view", expanded=False):
            _show_forgemill_http(http_url)
    elif source_choice != "serial" and not _on_cloud():
        st.caption(
            "Press **Cycle start** on the CNC mill. This page auto-starts the milling simulator "
            "and shows Ra, wear, temperature, vibration and hard-stop status live. "
            "It stops when you press Hold/Stop or the cycle ends."
        )
    elif _on_cloud() and not mill_http:
        st.caption(
            "Cloud demo: press **Start simulator**. Ra, wear, temperature, vibration and hard-stop "
            "run on the physics twin. Software Hold is not a certified e-stop. Simulated labels are not laboratory results."
        )

    if st.session_state.error:
        st.error(st.session_state.error)

    if _http_mill_live():
        _follow_cycle_start(cfg, source_choice)

    if st.session_state.running and st.session_state.source is not None:
        try:
            frame = st.session_state.source.read_frame()
            result = infer(frame, ra_spec_um=ra_spec, horizon_s=float(horizon))
            result = _apply_manual_readings(
                result,
                use_manual=use_manual_readings,
                ra=ra_manual,
                vb=vb_manual,
                rate=rate_manual,
                temp=temp_manual,
                vib=vib_manual,
                force=force_manual,
                ra_spec_um=ra_spec,
            )
            st.session_state.latest = result
            hist = st.session_state.history
            hist["t"].append(result.frame.time_s)
            hist["p"].append(result.forecast.probability)
            hist["ra"].append(
                result.frame.true_ra_um
                if result.frame.true_ra_um is not None
                else result.forecast.predicted_ra_um
            )
            hist["vib"].append(result.features.vib_rms)
            hist["force"].append(result.features.force_rms)
            hist["power"].append(result.features.spindle_power_w)
            hist["temp"].append(result.forecast.tool.temperature_c)
            hist["vb"].append(result.forecast.tool.vb_mm)
            hist["rate"].append(result.forecast.tool.wear_rate_um_s)
            hist["health"].append(result.forecast.tool.tool_health_pct)
            hist["feed"].append(result.frame.feed_mm_tooth)
            hist["rpm"].append(result.frame.rpm)

            limits = limits_from_result(
                result,
                ra_set=ra_set, ra_stop=ra_hard, ra_on=ra_on, ra_estop=ra_estop,
                vb_set=vb_set, vb_stop=vb_hard, vb_on=vb_on, vb_estop=vb_estop,
                rate_set=rate_set, rate_stop=rate_hard, rate_on=rate_on, rate_estop=rate_estop,
                temp_set=temp_set, temp_stop=temp_hard, temp_on=temp_on, temp_estop=temp_estop,
                vib_set=vib_set, vib_stop=vib_hard, vib_on=vib_on, vib_estop=vib_estop,
                force_set=force_set, force_stop=force_hard, force_on=force_on, force_estop=force_estop,
                risk_set=risk_set, risk_stop=risk_hard, risk_on=risk_on, risk_estop=risk_estop,
            )
            decision = decide(
                limits,
                feed=result.frame.feed_mm_tooth,
                rpm=result.frame.rpm,
                min_feed=0.09,
            )
            cooldown_ok = result.frame.time_s - st.session_state.last_override_t >= 2.0
            ra_now = (
                result.frame.true_ra_um
                if result.frame.true_ra_um is not None
                else result.forecast.predicted_ra_um
            )
            hist_keys = {
                "ra": "ra", "vb": "vb", "rate": "rate", "temp": "temp",
                "vib": "vib", "force": "force", "risk": "p",
            }
            t_hist = list(hist["t"])
            alerts: list[dict] = []
            soonest_eta: float | None = None
            ra_eta: float | None = None
            for lim in limits:
                if not lim.enabled:
                    continue
                series = list(hist[hist_keys[lim.key]])
                if lim.key == "risk":
                    series = [100.0 * v for v in series]
                eta = eta_seconds(t_hist, series, lim.stop_limit)
                if lim.key == "ra":
                    ra_eta = eta
                frac = (lim.value / lim.stop_limit) if lim.stop_limit > 0 else 0.0
                over_desired = lim.value > lim.setpoint
                approaching = (
                    over_desired
                    or frac >= 0.70
                    or (eta is not None and eta <= 12.0)
                )
                if approaching and lim.value < lim.stop_limit:
                    alerts.append(
                        {"label": lim.label, "eta_s": eta, "value": lim.value, "stop": lim.stop_limit, "frac": frac}
                    )
                    if eta is not None and (soonest_eta is None or eta < soonest_eta):
                        soonest_eta = eta
            st.session_state.alerts = alerts
            st.session_state.soonest_eta_s = soonest_eta
            st.session_state.ra_eta_s = ra_eta

            crossed = [
                lim for lim in limits
                if lim.enabled and lim.key != "risk" and lim.value >= lim.stop_limit
            ]
            if ra_on and ra_now >= ra_hard and not any(lim.key == "ra" for lim in crossed):
                crossed.extend(lim for lim in limits if lim.key == "ra")
            if crossed or decision.action == "stop":
                hits = crossed or [lim for lim in limits if lim.label in decision.hard_stops]
                why = "Automatic hard stop: " + "; ".join(
                    f"{lim.label} {lim.value:.3g} {lim.unit} reached hard-stop {lim.stop_limit:.3g} {lim.unit}"
                    for lim in hits
                ) if hits else (decision.reason or "Automatic hard stop")
                halt_run(why)
                decision.applied = True
                decision.action = "stop"
                decision.message = why + ". Machine halted automatically."
                st.session_state.control = {"decision": decision, "limits": limits}
            elif decision.action in {"reduce_feed", "reduce_rpm"} and cooldown_ok:
                if st.session_state.get("override_count", 0) < 2:
                    if decision.action == "reduce_feed":
                        st.session_state.source.apply_overrides(feed_mm_tooth=decision.feed_mm_tooth)
                    else:
                        st.session_state.source.apply_overrides(rpm=decision.rpm)
                    st.session_state.last_override_t = result.frame.time_s
                    st.session_state.override_count = st.session_state.get("override_count", 0) + 1
                st.session_state.control = {"decision": decision, "limits": limits}
            else:
                st.session_state.control = {"decision": decision, "limits": limits}
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if msg.startswith("Cycle stop"):
                problem = _problem_stop_reason()
                if problem:
                    halt_run(problem)
                else:
                    halt_run(
                        "Machining complete on CNC — no safety barrier was crossed",
                        freeze_mill=False,
                    )
            else:
                st.session_state.running = False
                st.session_state.error = f"Data link failed: {exc}"

    result = st.session_state.latest
    if result is None:
        if st.session_state.get("stopped"):
            if _is_safe_complete():
                st.markdown(
                    "<div class='alert-green'><b>GREEN ALERT — CYCLE COMPLETE, NO PROBLEM</b><br>"
                    f"{st.session_state.get('stop_reason') or 'Programme finished.'}<br>"
                    "Safety barriers were not crossed. You can Cycle start again with the same limits.</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    "<div class='alert-red'><b>RED ALERT — STOPPED</b><br>"
                    f"{st.session_state.get('stop_reason') or 'Programme stopped.'}<br>"
                    "Download the stop-incident PDF below.</div>",
                    unsafe_allow_html=True,
                )
            _show_mill_xyz()
            _show_stop_record()
            return
        if source_choice == "http":
            mill = bridge_status()
            if mill.get("ok"):
                st.info(
                    "HTTP mill is connected on this page. Press **Cycle start** in **Mill commands** above. "
                    "ForgeMill will run, and readings appear here until Hold / Stop / M30."
                )
            _show_mill_xyz()
            _show_safety_barriers(str(st.session_state.get("test_gcode") or "Mill default (physics twin)"))
            return
        st.info(
            "Click **▶ Start run**, or **Start simulator** for a local twin with no CNC."
        )
        with st.expander("How this dashboard connects to the machine", expanded=True):
            st.markdown(_ARCHITECTURE_MD)
        return

    fc = result.forecast
    alerts = st.session_state.get("alerts") or []
    soonest_eta = st.session_state.get("soonest_eta_s")
    ra_eta = st.session_state.get("ra_eta_s")
    approaching = bool(alerts) and not st.session_state.get("stopped", False)
    status, status_cls = machine_status(
        fc.probability,
        result.degraded,
        result.regime.regime_id,
        st.session_state.get("stopped", False),
        approaching=approaching,
    )
    tool = fc.tool
    ra_true = result.frame.true_ra_um
    vb_true = result.frame.true_vb_mm

    if st.session_state.get("stopped") and _is_safe_complete() and not result.degraded:
        held = st.session_state.get("stop_xyz") or st.session_state.get("mill_xyz") or {}
        st.markdown(
            "<div class='alert-green'><b>GREEN ALERT — CYCLE COMPLETE, NO PROBLEM</b><br>"
            f"{st.session_state.get('stop_reason') or 'Programme finished.'}<br>"
            "Safety barriers were not crossed. You can Cycle start again with the same limits. "
            f"End pose X {_fmt_axis(held.get('x'))} · Y {_fmt_axis(held.get('y'))} · Z {_fmt_axis(held.get('z'))}."
            "</div>",
            unsafe_allow_html=True,
        )
    elif alerts or st.session_state.get("stopped") or result.degraded:
        lines = []
        for a in alerts:
            lines.append(
                f"{a['label']} is at {a['value']:.3g} "
                f"({a['frac']:.0%} of hard stop {a['stop']:.3g}) · hard stop in {_fmt_eta(a['eta_s'])}"
            )
        stop_reason = st.session_state.get("stop_reason") or ""
        if st.session_state.get("stopped"):
            lines = [stop_reason] if stop_reason else ["Monitor halted."]
            held = st.session_state.get("stop_xyz") or st.session_state.get("mill_xyz") or {}
            lines.append(
                "CNC held at "
                f"X {_fmt_axis(held.get('x'))} · "
                f"Y {_fmt_axis(held.get('y'))} · "
                f"Z {_fmt_axis(held.get('z'))}"
            )
            if not _is_safe_complete():
                lines.append("Download the stop-incident PDF below — why it stopped, values at stop, and measures to take.")
        elif not lines and result.degraded:
            lines.append("Surface integrity is degraded (Ra or VB over specification). Hard stop is armed.")
        timer = _fmt_eta(soonest_eta if soonest_eta is not None else ra_eta)
        headline = (
            "STOPPED"
            if st.session_state.get("stopped")
            else f"RED ALERT — hard stop in <span class='alert-timer'>{timer}</span>"
        )
        st.markdown(
            f"<div class='alert-red'><b>{headline}</b><br>" + "<br>".join(lines) + "</div>",
            unsafe_allow_html=True,
        )
    else:
        regime_name = result.regime.name.split("—")[0].strip()
        st.markdown(
            f"<div class='alert-green'><b>GREEN ALERT — NO PROBLEM</b><br>"
            f"All safety barriers are OK. Cutting regime is <b>{regime_name}</b> "
            f"({result.regime.name.split('—')[-1].strip() if '—' in result.regime.name else result.regime.name}). "
            f"Keep Desired max / Hard stop on the recommended values for this G-code to stay green. "
            f"Software Hold is not a certified e-stop.</div>",
            unsafe_allow_html=True,
        )

    st.markdown("**CNC tool position**")
    _show_mill_xyz()
    if st.session_state.get("stopped"):
        _show_stop_record()
    _show_texture(result)

    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.markdown(f"<div class='{status_cls}'>{status}</div><div class='muted'>machine status</div>", unsafe_allow_html=True)
    k2.metric("Current regime", result.regime.name.split("—")[0].strip(), f"{result.regime.confidence:.0%} confidence")
    k3.metric(f"P(degradation in {horizon:.0f} s)", f"{fc.probability:.1%}")
    k4.metric("Flank wear VB", f"{tool.vb_mm:.3f} mm", tool.stage)
    k5.metric("Wear rate", f"{tool.wear_rate_um_s:.2f} μm/s", f"{tool.wear_rate_um_min:.0f} μm/min")
    k6.metric("Temperature", f"{tool.temperature_c:.1f} °C", f"model {tool.predicted_temperature_c:.1f} °C")

    control_ra = ra_true if ra_true is not None else fc.predicted_ra_um
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Tool health", f"{tool.tool_health_pct:.0f}%", "100% = new, 0% = VB 0.30 mm")
    m2.metric("Ra used for stop/control", f"{control_ra:.2f} μm", f"desired {ra_set:.2f} · hard stop {ra_hard:.2f}")
    m3.metric("Timer to Ra hard stop", _fmt_eta(ra_eta), "also stops at M30 when the CNC program ends")
    m4.metric("ML predicted Ra", f"{fc.predicted_ra_um:.2f} μm", "not used for the stop if true Ra exists")

    _show_safety_barriers(
        str(st.session_state.get("test_gcode") or "Mill default (physics twin)"),
        result.regime.regime_id,
        {
            "ra": control_ra,
            "vb": tool.vb_mm,
            "rate": tool.wear_rate_um_s,
            "temp": tool.temperature_c,
            "vib": result.features.vib_rms,
            "force": result.features.force_rms,
        },
    )

    a1, a2, a3, a4 = st.columns(4)
    rul = getattr(tool, "remaining_life_s", None)
    a1.metric("Remaining useful life", _fmt_eta(rul) if rul is not None else "—", "time to VB 0.30 mm (model)")
    a2.metric("Anomaly score", f"{getattr(tool, 'anomaly_score', 0.0):.2f}", "Isolation Forest · 0 normal, 1 odd")
    a3.metric("Material removal rate", f"{getattr(tool, 'mrr_cm3_min', 0.0):.2f} cm³/min", "ap · ae · vf")
    a4.metric("Specific cutting energy", f"{getattr(tool, 'specific_energy_j_mm3', 0.0):.3f} J/mm³", "P / MRR")

    truth_bits = []
    if ra_true is not None:
        truth_bits.append(f"true Ra = {ra_true:.2f} μm")
    if vb_true is not None:
        truth_bits.append(f"true VB = {vb_true:.3f} mm")
    truth = f" ({'; '.join(truth_bits)})." if truth_bits else "."
    st.markdown(
        f"<div class='panel'><b>Decision support</b> — {fc.recommendation}<br>"
        f"<span class='muted'>Model: {fc.trained_on}. Lab Ra and VB are still required "
        f"before you treat numbers as experimental results{truth}</span></div>",
        unsafe_allow_html=True,
    )

    ctrl = st.session_state.get("control")
    if ctrl is not None:
        decision = ctrl["decision"]
        limits = ctrl["limits"]
        st.markdown(
            f"<div class='panel'><b>Auto supervisor</b> — {decision.message}<br>"
            f"<span class='muted'>Feed {result.frame.feed_mm_tooth:.3f} mm/tooth · "
            f"spindle {result.frame.rpm:.0f} rpm"
            + (f" · next feed {decision.feed_mm_tooth:.3f}" if decision.action == "reduce_feed" else "")
            + (f" · next rpm {decision.rpm:.0f}" if decision.action == "reduce_rpm" else "")
            + "</span></div>",
            unsafe_allow_html=True,
        )
        st.table(
            {
                "Parameter": [lim.label for lim in limits],
                "Now": [f"{lim.value:.3g} {lim.unit}" for lim in limits],
                "Desired max": [f"{lim.setpoint:.3g} {lim.unit}" for lim in limits],
                "Hard stop": [f"{lim.stop_limit:.3g} {lim.unit}" for lim in limits],
                "State": [
                    "STOP" if lim.enabled and lim.value >= lim.stop_limit
                    else "ALERT" if lim.enabled and lim.stop_limit > 0 and lim.value >= 0.85 * lim.stop_limit
                    else "HIGH" if lim.enabled and lim.value > lim.setpoint
                    else "OK"
                    for lim in limits
                ],
            }
        )

    left, right = st.columns((1.35, 1.0))
    times = list(st.session_state.history["t"])
    with left:
        st.plotly_chart(
            waveform_fig(result.frame.vibration, result.frame.sample_rate_hz, "Vibration window", "#6EA8FF", "g"),
            width="stretch",
        )
        st.plotly_chart(
            waveform_fig(result.frame.force, result.frame.sample_rate_hz, "Cutting force window", "#D15A2A", "N"),
            width="stretch",
        )
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Vibration RMS", f"{result.features.vib_rms:.3f}")
        c2.metric("Force RMS", f"{result.features.force_rms:.1f} N")
        c3.metric("Spindle power", f"{result.features.spindle_power_w:.0f} W")
        c4.metric("Temp vs model", f"{tool.temperature_c - tool.predicted_temperature_c:+.1f} °C")
        st.plotly_chart(
            history_fig(times, list(st.session_state.history["ra"]), "Ra used for control / stop", "#C48A1A", "μm", hline=ra_hard),
            width="stretch",
        )
        st.plotly_chart(contrib_fig(fc.contributions), width="stretch")

    with right:
        st.plotly_chart(
            history_fig(times, list(st.session_state.history["p"]), "Degradation probability", "#C43A3A", "P(D=1)"),
            width="stretch",
        )
        st.plotly_chart(
            history_fig(times, list(st.session_state.history["vb"]), "Flank wear VB", "#A78BFA", "mm", hline=0.30),
            width="stretch",
        )
        st.plotly_chart(
            history_fig(times, list(st.session_state.history["temp"]), "Cutting temperature", "#D15A2A", "°C"),
            width="stretch",
        )
        st.plotly_chart(
            history_fig(times, list(st.session_state.history["rate"]), "Tool wear rate", "#6EA8FF", "μm/s"),
            width="stretch",
        )
        if st.session_state.history["feed"]:
            st.plotly_chart(
                history_fig(times, list(st.session_state.history["feed"]), "Commanded feed", "#3D9A6A", "mm/tooth"),
                width="stretch",
            )

    st.caption(
        f"Source {result.frame.source_name} · t = {result.frame.time_s:.1f} s · "
        f"Vc = {result.frame.cutting_speed_m_min:.1f} m/min · "
        f"physics residual = {result.features.physics_residual:.3f} · "
        f"regime: {result.regime.name}"
    )

    with st.expander("How this dashboard connects to the machine"):
        st.markdown(_ARCHITECTURE_MD)

    if st.session_state.running:
        time.sleep(max(cfg["dashboard"]["refresh_ms"] / 1000.0, 0.05))
        st.rerun()


_ARCHITECTURE_MD = """
Set **Data source = http**. The hooked ForgeMill is loaded in this monitor at
**http://127.0.0.1:8766/**.

**Then, on this monitor**, press **Cycle start**. The mill follows that command.
**Hold** and **Stop** are also given here. The live Ra / VB / temperature / vibration
panel starts with Cycle start and stops at Hold, Stop, M30 or a typed hard-stop.

Do not treat software Hold / Stop as a certified CNC e-stop.
"""


if __name__ == "__main__":
    main()
