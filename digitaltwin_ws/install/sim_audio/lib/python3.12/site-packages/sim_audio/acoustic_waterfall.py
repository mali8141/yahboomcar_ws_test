#!/usr/bin/env python3
"""
acoustic_waterfall.py
=====================
Offline analysis of a recorded drive: 3-D waterfall plot and 2-D band plots
of the robot's microphone signal, plus CSV tables of the results.

Input is a ROS 2 bag (MCAP or sqlite3) recorded while the robot drives, e.g.

  ros2 bag record /uma16/audio /ground_truth/M3Pro/odom -o ~/bags/drive_s1_s2

The tool reads the bag with the pure-Python `rosbags` library, so ROS does not
have to be sourced and the analysis can run on any machine.

Processing
----------
  1. Every message on the audio topic (one chunk, 8192 samples at 48 kHz) is
     reduced to one channel and turned into an amplitude spectrum in dBFS
     (Hann window, same scaling as fft_monitor: a sine of peak amplitude A
     reads 20·log10(A) dBFS).
  2. The robot position at the time each chunk was received is interpolated
     from the pose topic (bag receive times are used for both topics, so both
     use the same clock).
  3. For every selected frequency band, the band level of each chunk is the
     strongest FFT bin inside the band. The chunk with the highest band level
     is that band's "peak point": when, where, and how far from its source the
     robot was when this band was loudest.

Outputs (written to --out)
--------------------------
  waterfall_3d.png   Spectra stacked over time (or distance travelled):
                     frequency × time × level, with each band's peak marked.
  bands_2d.png       (a) spectrogram (top view of the waterfall) with the bands
                         highlighted,
                     (b) band level over time / distance travelled, peaks
                         annotated,
                     (c) band level over distance to its source (needs
                         --metadata).
  band_levels.csv    One row per chunk: time, robot x/y, distance travelled,
                     level of every band (and distance to its source).
  peaks.csv          One row per band: peak level, time, robot x/y, distance
                     travelled, distance to its source.

Band selection
--------------
  --band FMIN FMAX      Any number of bands in Hz, e.g. --band 2450 2550.
  --metadata FILE       The field's <stem>_metadata.json. Gives the true source
                        positions (for distance-to-source) and, if no --band is
                        given, one band per source around its strongest tone
                        (±--band-halfwidth Hz). A manual band is linked to a
                        source if exactly one source has a tone inside it.

Usage
-----
  ros2 run sim_audio acoustic_waterfall ~/bags/drive_s1_s2 \\
      --metadata ~/maps/all_sources_walls_metadata.json
  ros2 run sim_audio acoustic_waterfall ~/bags/drive_s1_s2 \\
      --band 850 950 --band 2450 2550 --axis path --show
  ros2 run sim_audio acoustic_waterfall ~/bags/drive_s1_s2 \\
      --metadata ~/maps/all_sources_metadata.json --interactive

Frequency explorer (--interactive)
----------------------------------
  Opens a window after the files are saved. Click any frequency in the
  max-hold spectrum or the spectrogram (or type it, or press ←/→ to step
  through the detected peaks) to see when and where along the drive that
  frequency was loudest and which source it belongs to. The selection is drawn
  as a red ridge in the rotatable 3-D waterfall. 's' saves the current view.

Dependencies
------------
  pip install rosbags --break-system-packages
  (numpy, matplotlib: already required by sim_audio)
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

_DBFS_FLOOR = -200.0


# ---------------------------------------------------------------------------
# Signal processing (same scaling as fft_monitor)
# ---------------------------------------------------------------------------

def amplitude_spectrum_db(x: np.ndarray, samplerate: int):
    """Return (freqs, level_dbfs) of a Hann-windowed real FFT of x."""
    x = np.asarray(x, dtype=np.float64)
    n = x.size
    window = np.hanning(n)
    amp = 2.0 * np.abs(np.fft.rfft(x * window)) / window.sum()
    amp[0] /= 2.0
    if n % 2 == 0:
        amp[-1] /= 2.0
    with np.errstate(divide='ignore'):
        level = 20.0 * np.log10(amp)
    level[~np.isfinite(level)] = _DBFS_FLOOR
    return np.fft.rfftfreq(n, d=1.0 / samplerate), level


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Band:
    f_min: float
    f_max: float
    label: str
    source: int | None = None          # index into sources, if linked

    @property
    def centre(self) -> float:
        return 0.5 * (self.f_min + self.f_max)


@dataclass
class Drive:
    t: np.ndarray        # [M] seconds since first used chunk
    xy: np.ndarray       # [M, 2] robot position at each chunk (m)
    path: np.ndarray     # [M] distance travelled since start (m)
    freqs: np.ndarray    # [F] Hz
    spec: np.ndarray     # [M, F] dBFS


# ---------------------------------------------------------------------------
# Bag reading
# ---------------------------------------------------------------------------

def _pose_xy(msg) -> tuple[float, float]:
    """x, y from nav_msgs/Odometry, PoseWithCovarianceStamped or PoseStamped."""
    pose = msg.pose
    if hasattr(pose, 'pose'):          # Odometry / PoseWithCovarianceStamped
        pose = pose.pose
    return float(pose.position.x), float(pose.position.y)


def read_bag(bag: Path, audio_topic: str, pose_topic: str, channel: int):
    """Return (t_audio [K], chunks [K, N], t_pose [P], xy_pose [P, 2]); times in s (bag clock)."""
    try:
        from rosbags.highlevel import AnyReader
        from rosbags.typesys import Stores, get_typestore
    except ImportError:
        sys.exit("ERROR: the 'rosbags' package is required:\n"
                 "  pip install rosbags --break-system-packages")

    t_audio, chunks, t_pose, xy_pose = [], [], [], []
    n_samples = None
    warned = False
    typestore = get_typestore(Stores.ROS2_JAZZY)
    with AnyReader([bag], default_typestore=typestore) as reader:
        topics = {c.topic: c for c in reader.connections}
        for wanted in (audio_topic, pose_topic):
            if wanted not in topics:
                sys.exit(f"ERROR: topic '{wanted}' not in bag. Topics: {sorted(topics)}")
        conns = [topics[audio_topic], topics[pose_topic]]
        for conn, t_ns, raw in reader.messages(connections=conns):
            msg = reader.deserialize(raw, conn.msgtype)
            t = t_ns * 1e-9
            if conn.topic == pose_topic:
                t_pose.append(t)
                xy_pose.append(_pose_xy(msg))
                continue
            data = np.asarray(msg.data, dtype=np.float32)
            n_ch = int(msg.layout.dim[1].size) if len(msg.layout.dim) >= 2 else 1
            if n_ch < 1 or data.size == 0 or data.size % n_ch:
                continue
            frames = data.reshape(-1, n_ch)
            ch = channel if channel < n_ch else 0
            if ch != channel and not warned:
                print(f"WARNING: channel {channel} not in data ({n_ch} channels); using 0")
                warned = True
            if n_samples is None:
                n_samples = frames.shape[0]
            if frames.shape[0] != n_samples:
                continue                   # keep one chunk length for the FFT
            t_audio.append(t)
            chunks.append(frames[:, ch].copy())

    if not chunks:
        sys.exit(f"ERROR: no usable messages on '{audio_topic}'")
    if not t_pose:
        sys.exit(f"ERROR: no messages on '{pose_topic}'")
    return (np.array(t_audio), np.stack(chunks),
            np.array(t_pose), np.array(xy_pose, dtype=np.float64))


def build_drive(t_audio, chunks, t_pose, xy_pose, samplerate: int,
                t_start: float | None, t_end: float | None) -> Drive:
    """FFT every chunk and attach the interpolated robot position."""
    order = np.argsort(t_pose)
    t_pose, xy_pose = t_pose[order], xy_pose[order]
    # Only chunks inside the pose time range (e.g. audio before the robot spawned is dropped)
    keep = (t_audio >= t_pose[0]) & (t_audio <= t_pose[-1])
    t0 = t_audio[keep][0] if keep.any() else None
    if t0 is None:
        sys.exit("ERROR: audio and pose time ranges do not overlap")
    rel = t_audio - t0
    if t_start is not None:
        keep &= rel >= t_start
    if t_end is not None:
        keep &= rel <= t_end
    if keep.sum() < 2:
        sys.exit("ERROR: fewer than 2 audio chunks in the selected time range")

    ta, ck = t_audio[keep], chunks[keep]
    xy = np.c_[np.interp(ta, t_pose, xy_pose[:, 0]), np.interp(ta, t_pose, xy_pose[:, 1])]
    path = np.r_[0.0, np.cumsum(np.hypot(*np.diff(xy, axis=0).T))]
    spec = []
    for c in ck:
        freqs, lv = amplitude_spectrum_db(c, samplerate)
        spec.append(lv)
    return Drive(t=ta - ta[0], xy=xy, path=path, freqs=freqs, spec=np.array(spec))


# ---------------------------------------------------------------------------
# Bands
# ---------------------------------------------------------------------------

def load_sources(metadata: Path):
    """Return [(x, y, [(tone_hz, intensity), ...]), ...] from a field metadata file."""
    meta = json.loads(Path(metadata).read_text())
    out = []
    for s in meta.get('sources', []):
        tones = [(0.5 * (b['freq_min'] + b['freq_max']), float(b.get('intensity', 1.0)))
                 for b in s.get('bands', [])]
        out.append((float(s['x']), float(s['y']), tones))
    return out


def make_bands(manual, sources, halfwidth: float) -> list[Band]:
    bands: list[Band] = []
    if manual:
        for lo, hi in manual:
            lo, hi = sorted((float(lo), float(hi)))
            owners = [i for i, (_, _, tones) in enumerate(sources)
                      if any(lo <= f <= hi for f, _ in tones)]
            src = owners[0] if len(owners) == 1 else None
            label = f"{lo:.0f}–{hi:.0f} Hz" + (f" (S{src})" if src is not None else '')
            bands.append(Band(lo, hi, label, src))
    else:
        for i, (_, _, tones) in enumerate(sources):
            if not tones:
                continue
            f, _ = max(tones, key=lambda ti: ti[1])       # strongest tone of the source
            bands.append(Band(f - halfwidth, f + halfwidth,
                              f"S{i} band {f - halfwidth:.0f}–{f + halfwidth:.0f} Hz", i))
    return bands


def band_levels(drive: Drive, band: Band) -> np.ndarray:
    m = (drive.freqs >= band.f_min) & (drive.freqs <= band.f_max)
    if not m.any():                                    # band narrower than one bin
        m = np.zeros_like(drive.freqs, dtype=bool)
        m[int(np.argmin(np.abs(drive.freqs - band.centre)))] = True
    return drive.spec[:, m].max(axis=1)


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def write_csvs(out: Path, drive: Drive, bands, levels, sources):
    dist = {}
    for b in bands:
        if b.source is not None:
            sx, sy, _ = sources[b.source]
            dist[b.label] = np.hypot(drive.xy[:, 0] - sx, drive.xy[:, 1] - sy)

    with open(out / 'band_levels.csv', 'w', newline='') as f:
        w = csv.writer(f)
        head = ['t_s', 'x_m', 'y_m', 'path_m']
        for b in bands:
            head.append(f'level_dbfs[{b.label}]')
            if b.label in dist:
                head.append(f'dist_to_S{b.source}_m')
        w.writerow(head)
        for k in range(len(drive.t)):
            row = [f'{drive.t[k]:.3f}', f'{drive.xy[k, 0]:.3f}', f'{drive.xy[k, 1]:.3f}',
                   f'{drive.path[k]:.3f}']
            for b, lv in zip(bands, levels):
                row.append(f'{lv[k]:.2f}')
                if b.label in dist:
                    row.append(f'{dist[b.label][k]:.3f}')
            w.writerow(row)

    peaks = []
    with open(out / 'peaks.csv', 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['band', 'f_min_hz', 'f_max_hz', 'peak_level_dbfs', 't_s',
                    'x_m', 'y_m', 'path_m', 'source', 'dist_to_source_m'])
        for b, lv in zip(bands, levels):
            k = int(np.argmax(lv))
            d = dist[b.label][k] if b.label in dist else None
            peaks.append((b, k, lv[k], d))
            w.writerow([b.label, f'{b.f_min:g}', f'{b.f_max:g}', f'{lv[k]:.2f}',
                        f'{drive.t[k]:.3f}', f'{drive.xy[k, 0]:.3f}', f'{drive.xy[k, 1]:.3f}',
                        f'{drive.path[k]:.3f}',
                        '' if b.source is None else f'S{b.source}',
                        '' if d is None else f'{d:.3f}'])
    return peaks, dist


def plot_all(out: Path, drive: Drive, bands, levels, peaks, dist, args):
    import matplotlib
    if not (args.show or args.interactive):
        matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    floor, top = args.db_floor, 0.0
    S = np.maximum(drive.spec, floor)
    axis_v = drive.t if args.axis == 'time' else drive.path
    axis_lbl = 'Time (s)' if args.axis == 'time' else 'Distance travelled (m)'
    colors = plt.rcParams['axes.prop_cycle'].by_key()['color']

    # ---------------- 3-D waterfall ----------------
    fig3 = plt.figure(figsize=(11, 7.5))
    ax = fig3.add_subplot(projection='3d')
    fm = (drive.freqs >= args.f_min) & (drive.freqs <= args.f_max) & (drive.freqs > 0)
    lf = np.log10(drive.freqs[fm])
    every = args.every or max(1, len(axis_v) // 40)
    rows = range(0, len(axis_v), every)
    cmap = plt.get_cmap('viridis')
    for n, i in enumerate(rows):
        ax.plot(lf, np.full(lf.size, axis_v[i]), S[i, fm],
                color=cmap(n / max(len(rows) - 1, 1)), lw=0.9)
    for j, (b, k, lv, _) in enumerate(peaks):
        if lv < floor:
            continue                       # no signal in this band
        c = colors[j % len(colors)]
        ax.scatter([math.log10(max(b.centre, 1e-3))], [axis_v[k]], [lv], color=c, s=50,
                   depthshade=False, zorder=10)
        ax.text(math.log10(max(b.centre, 1e-3)), axis_v[k], lv + 6,
                f"{b.label.split(' band')[0] if ' band' in b.label else b.label}\n"
                f"{lv:.1f} dB", color=c, fontsize=8, ha='center')
    ticks = [t for t in (50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000)
             if args.f_min <= t <= args.f_max]
    ax.set_xticks(np.log10(ticks))
    ax.set_xticklabels([f'{t:g}' for t in ticks])
    ax.set_xlabel('Frequency (Hz)')
    ax.set_ylabel(axis_lbl)
    ax.set_zlabel('Level (dBFS)')
    ax.set_zlim(floor, top)
    ax.view_init(elev=args.elev, azim=args.azim)
    ax.set_title(f'3-D waterfall — {args.bag.name}\n'
                 f'{len(rows)} of {len(axis_v)} spectra shown (every {every}), '
                 f'peak of each band marked')
    fig3.subplots_adjust(left=0.02, right=0.95, bottom=0.04, top=0.92)
    fig3.savefig(out / 'waterfall_3d.png', dpi=args.dpi)

    # ---------------- 2-D views ----------------
    has_dist = bool(dist)
    fig2, axs = plt.subplots(3 if has_dist else 2, 1,
                             figsize=(10, 11 if has_dist else 7.5),
                             constrained_layout=True)
    a = axs[0]
    im = a.pcolormesh(axis_v, drive.freqs, S.T, cmap='magma', vmin=floor, vmax=top,
                      shading='nearest')
    for j, b in enumerate(bands):
        c = colors[j % len(colors)]
        a.axhspan(b.f_min, b.f_max, color=c, alpha=0.3)
        a.text(axis_v[-1], b.f_max, f' {b.label}', color=c, fontsize=8, va='bottom', ha='right')
    a.set_yscale('log')
    a.set_ylim(max(args.f_min, drive.freqs[1]), args.f_max)
    a.set_xlabel(axis_lbl)
    a.set_ylabel('Frequency (Hz)')
    a.set_title('Spectrogram (top view of the waterfall) with selected bands')
    fig2.colorbar(im, ax=a, label='dBFS')

    a = axs[1]
    for j, (b, lv) in enumerate(zip(bands, levels)):
        c = colors[j % len(colors)]
        a.plot(axis_v, lv, color=c, lw=1.4, label=b.label)
    unit = 's' if args.axis == 'time' else 'm'
    rows_txt = [f"{'band':<22}{'peak':>8}{'at':>9}{'robot (x, y)':>17}{'to src':>8}"]
    for j, (b, k, lv, d) in enumerate(peaks):
        if lv < floor:
            rows_txt.append(f"{b.label[:21]:<22}{'no signal':>8}")
            continue                       # no signal in this band
        c = colors[j % len(colors)]
        a.plot(axis_v[k], lv, 'o', color=c, ms=8, mec='black', mew=0.6)
        a.annotate(f'P{j + 1}', (axis_v[k], lv), xytext=(0, 7), textcoords='offset points',
                   ha='center', fontsize=9, weight='bold', color=c)
        rows_txt.append(
            f"P{j + 1} {b.label[:18]:<19}{lv:7.1f} dB{axis_v[k]:6.1f} {unit}"
            f"  ({drive.xy[k, 0]:5.2f}, {drive.xy[k, 1]:5.2f})"
            + (f"{d:6.2f} m" if d is not None else ''))
    a.text(0.01, 0.02, '\n'.join(rows_txt), transform=a.transAxes, fontsize=7.5,
           family='monospace', va='bottom',
           bbox=dict(boxstyle='round', fc='white', ec='0.7', alpha=0.9))
    a.set_xlabel(axis_lbl)
    a.set_ylabel('Band level (dBFS)')
    a.set_ylim(floor, top + 5)
    a.grid(alpha=0.3)
    a.legend(loc='upper right', fontsize=8)
    a.set_title('Band level along the drive: when and where is each band loudest?')

    if has_dist:
        a = axs[2]
        for j, (b, lv) in enumerate(zip(bands, levels)):
            if b.label not in dist:
                continue
            a.plot(dist[b.label], lv, '.', ms=3, color=colors[j % len(colors)],
                   label=f'{b.label} vs distance to S{b.source}')
        a.set_xscale('log')
        a.set_xlabel('Distance from robot to the band\'s source (m, log scale)')
        a.set_ylabel('Band level (dBFS)')
        a.set_ylim(floor, top + 5)
        a.grid(alpha=0.3, which='both')
        a.legend(fontsize=8)
        a.set_title('Band level over distance to source: comparison of sources')

    fig2.savefig(out / 'bands_2d.png', dpi=args.dpi)
    if args.show:
        plt.show()
    else:
        plt.close(fig3)
        plt.close(fig2)


# ---------------------------------------------------------------------------
# Interactive frequency explorer (--interactive)
# ---------------------------------------------------------------------------

def local_peaks(level: np.ndarray, freqs: np.ndarray, f_min: float, f_max: float,
                min_db: float) -> np.ndarray:
    """Indices of local maxima of a spectrum inside [f_min, f_max] above min_db."""
    l = level
    is_pk = np.zeros(l.size, dtype=bool)
    is_pk[1:-1] = (l[1:-1] > l[:-2]) & (l[1:-1] >= l[2:])
    is_pk &= (l >= min_db) & (freqs >= f_min) & (freqs <= f_max)
    return np.nonzero(is_pk)[0]


def match_sources(f_hz: float, sources, tol_hz: float):
    """Indices of sources that have a tone within tol_hz of f_hz, closest first."""
    hits = []
    for i, (_, _, tones) in enumerate(sources):
        if not tones:
            continue
        d = min(abs(f - f_hz) for f, _ in tones)
        if d <= tol_hz:
            hits.append((d, i))
    return [i for _, i in sorted(hits)]


class FrequencyExplorer:
    """Click any frequency to see when and where along the drive it was loudest.

    Panels: 3-D waterfall (rotate with the mouse; the selected frequency is
    drawn as a red ridge), max-hold spectrum (strongest level each frequency
    reached during the whole drive; detected peaks marked), spectrogram, and
    the level of the selected frequency over time with its peak.

    Select a frequency by
      - left-clicking in the max-hold spectrum or the spectrogram
        (the click snaps to the strongest frequency within ±snap Hz),
      - typing it into the box at the bottom and pressing Enter,
      - pressing → / ← to jump to the next / previous detected peak.
    Press 's' to save the current view as a PNG in the output folder.
    """

    def __init__(self, drive: Drive, sources, args, out: Path):
        import matplotlib.pyplot as plt
        from matplotlib.widgets import TextBox
        self.plt = plt
        self.d, self.sources, self.args, self.out = drive, sources, args, out
        self.floor = args.db_floor
        self.S = np.maximum(drive.spec, self.floor)
        self.axis_v = drive.t if args.axis == 'time' else drive.path
        self.unit = 's' if args.axis == 'time' else 'm'
        self.axis_lbl = 'Time (s)' if args.axis == 'time' else 'Distance travelled (m)'
        self.df = float(drive.freqs[1] - drive.freqs[0])
        self.snap = max(args.snap_hz, 2 * self.df)
        self.tol = max(3 * self.df, 10.0)              # tone ↔ source matching tolerance
        self.maxhold = self.S.max(axis=0)
        self.peaks = local_peaks(self.maxhold, drive.freqs, args.f_min, args.f_max,
                                 self.floor + 10.0)
        self.sel_artists = []
        self.k_f = None

        fig = plt.figure(figsize=(15, 9.5))
        self.fig = fig
        try:
            fig.canvas.manager.set_window_title(f'acoustic_waterfall — {args.bag.name}')
        except Exception:
            pass
        gs = fig.add_gridspec(2, 2, left=0.05, right=0.98, top=0.93, bottom=0.12,
                              wspace=0.18, hspace=0.32)
        self.ax3 = fig.add_subplot(gs[0, 0], projection='3d')
        self.axm = fig.add_subplot(gs[0, 1])
        self.axs = fig.add_subplot(gs[1, 0])
        self.axl = fig.add_subplot(gs[1, 1])
        self._draw_static()

        self.info = fig.text(0.05, 0.035, '', fontsize=10, family='monospace', va='center')
        tb_ax = fig.add_axes([0.80, 0.02, 0.10, 0.04])
        self.box = TextBox(tb_ax, 'Frequency (Hz) ', initial='')
        self.box.on_submit(self._on_text)
        fig.text(0.98, 0.075, 'click a frequency · ←/→ next peak · s = save view',
                 ha='right', fontsize=8, color='0.4')
        fig.canvas.mpl_connect('button_press_event', self._on_click)
        fig.canvas.mpl_connect('key_press_event', self._on_key)

        if self.peaks.size:
            self.select_bin(int(self.peaks[np.argmax(self.maxhold[self.peaks])]))

    # ---------------- drawing ----------------

    def _draw_static(self):
        d, S, a = self.d, self.S, self.args
        fm = (d.freqs >= a.f_min) & (d.freqs <= a.f_max) & (d.freqs > 0)
        self.fm = fm
        lf = np.log10(d.freqs[fm])
        ticks = [t for t in (50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000)
                 if a.f_min <= t <= a.f_max]

        # 3-D waterfall
        ax = self.ax3
        every = a.every or max(1, len(self.axis_v) // 40)
        rows = list(range(0, len(self.axis_v), every))
        cmap = self.plt.get_cmap('viridis')
        for n, i in enumerate(rows):
            ax.plot(lf, np.full(lf.size, self.axis_v[i]), S[i, fm],
                    color=cmap(n / max(len(rows) - 1, 1)), lw=0.7, alpha=0.8)
        ax.set_xticks(np.log10(ticks))
        ax.set_xticklabels([f'{t:g}' for t in ticks], fontsize=8)
        ax.set_xlabel('Frequency (Hz)', fontsize=9)
        ax.set_ylabel(self.axis_lbl, fontsize=9)
        ax.set_zlabel('dBFS', fontsize=9)
        ax.set_zlim(self.floor, 0)
        ax.view_init(elev=a.elev, azim=a.azim)
        ax.set_title('3-D waterfall (drag to rotate) — selection in red', fontsize=10)

        # Max-hold spectrum with detected peaks
        ax = self.axm
        ax.plot(d.freqs[1:], self.maxhold[1:], color='0.25', lw=0.9)
        ax.plot(d.freqs[self.peaks], self.maxhold[self.peaks], 'v', color='tab:blue', ms=5)
        for k in self.peaks:
            fk = self.refine(k)
            src = match_sources(fk, self.sources, self.tol)
            tag = f"{fk:.0f}" + (f"\nS{src[0]}" if src else '')
            ax.annotate(tag, (d.freqs[k], self.maxhold[k]), xytext=(0, 6),
                        textcoords='offset points', ha='center', fontsize=7)
        ax.set_xscale('log')
        ax.set_xlim(a.f_min, a.f_max)
        ax.set_ylim(self.floor, 8)
        ax.grid(alpha=0.3, which='both')
        ax.set_xlabel('Frequency (Hz) — click to select', fontsize=9)
        ax.set_ylabel('Max level over drive (dBFS)', fontsize=9)
        ax.set_title(f'Max-hold spectrum: {self.peaks.size} peaks found', fontsize=10)

        # Spectrogram on a log-frequency grid (fast to draw, easy to click)
        edges = np.linspace(math.log10(max(a.f_min, d.freqs[1])), math.log10(a.f_max), 401)
        lo = np.searchsorted(d.freqs, 10 ** edges[:-1])
        hi = np.searchsorted(d.freqs, 10 ** edges[1:])
        img = np.empty((400, S.shape[0]))
        for r in range(400):
            if hi[r] > lo[r]:
                img[r] = S[:, lo[r]:hi[r]].max(axis=1)
            else:
                img[r] = S[:, min(lo[r], S.shape[1] - 1)]
        ax = self.axs
        ax.imshow(img, aspect='auto', origin='lower', cmap='magma', vmin=self.floor, vmax=0,
                  extent=[self.axis_v[0], self.axis_v[-1], edges[0], edges[-1]],
                  interpolation='nearest')
        ax.set_yticks(np.log10(ticks))
        ax.set_yticklabels([f'{t:g}' for t in ticks])
        ax.set_xlabel(self.axis_lbl, fontsize=9)
        ax.set_ylabel('Frequency (Hz) — click to select', fontsize=9)
        ax.set_title('Spectrogram', fontsize=10)

        self.axl.set_ylim(self.floor, 5)

    # ---------------- selection ----------------

    def refine(self, k: int) -> float:
        """Frequency of bin k refined by parabolic interpolation on the max-hold spectrum."""
        k = int(np.clip(k, 1, self.d.freqs.size - 2))
        y0, y1, y2 = self.maxhold[k - 1:k + 2]
        den = y0 - 2 * y1 + y2
        p = float(np.clip(0.5 * (y0 - y2) / den, -0.5, 0.5)) if den != 0 else 0.0
        return float(self.d.freqs[k] + p * self.df)

    def select_freq(self, f_hz: float):
        d = self.d
        m = np.nonzero(np.abs(d.freqs - f_hz) <= self.snap)[0]
        if m.size == 0:
            m = np.array([int(np.argmin(np.abs(d.freqs - f_hz)))])
        self.select_bin(int(m[np.argmax(self.maxhold[m])]))

    def select_bin(self, k_f: int):
        d, a, plt = self.d, self.args, self.plt
        k_f = int(np.clip(k_f, 1, d.freqs.size - 2))
        self.k_f = k_f
        # Level of this frequency over the drive: strongest of bin and neighbours
        series = self.S[:, k_f - 1:k_f + 2].max(axis=1)
        k_t = int(np.argmax(series))
        lv = float(series[k_t])
        f_sel = self.refine(k_f)
        self.f_sel = f_sel
        x, y = d.xy[k_t]
        src = match_sources(f_sel, self.sources, self.tol)

        for art in self.sel_artists:
            try:
                art.remove()
            except Exception:
                pass
        self.sel_artists = []
        lf = math.log10(max(f_sel, 1e-3))

        # 3-D: red ridge along the drive at the selected frequency + peak marker
        self.sel_artists += self.ax3.plot(np.full(series.size, lf), self.axis_v, series,
                                          color='red', lw=2.0, zorder=10)
        self.sel_artists.append(self.ax3.scatter([lf], [self.axis_v[k_t]], [lv], color='red',
                                                 s=60, depthshade=False, zorder=11,
                                                 edgecolors='black'))
        # Max-hold: vertical marker
        self.sel_artists.append(self.axm.axvline(f_sel, color='red', lw=1.2))
        # Spectrogram: horizontal line + peak point
        self.sel_artists.append(self.axs.axhline(lf, color='cyan', lw=1.0, alpha=0.8))
        self.sel_artists += self.axs.plot(self.axis_v[k_t], lf, 'o', mfc='none', mec='cyan',
                                          ms=12, mew=2)
        # Level over time
        ax = self.axl
        ax.cla()
        ax.plot(self.axis_v, series, color='red', lw=1.3)
        ax.plot(self.axis_v[k_t], lv, 'o', color='red', mec='black', ms=9)
        ax.axvline(self.axis_v[k_t], color='0.5', ls=':', lw=1)
        ax.annotate(f'peak {lv:.1f} dB\n{self.axis_v[k_t]:.1f} {self.unit}',
                    (self.axis_v[k_t], lv), xytext=(8, 4), textcoords='offset points',
                    fontsize=9)
        ax.set_ylim(self.floor, 5)
        ax.set_xlim(self.axis_v[0], self.axis_v[-1])
        ax.grid(alpha=0.3)
        ax.set_xlabel(self.axis_lbl, fontsize=9)
        ax.set_ylabel('Level (dBFS)', fontsize=9)
        ax.set_title(f'Level of {f_sel:.1f} Hz along the drive', fontsize=10)

        if lv <= self.floor:
            src_txt = 'no signal at this frequency'
        elif src:
            sx, sy, _ = self.sources[src[0]]
            dist = math.hypot(x - sx, y - sy)
            src_txt = (f"source S{src[0]} at ({sx:.2f}, {sy:.2f}), robot {dist:.2f} m from it"
                       + (f"  (also matches S{', S'.join(map(str, src[1:]))})"
                          if len(src) > 1 else ''))
        elif self.sources:
            src_txt = 'source: unknown (not a tone of any source in the metadata)'
        else:
            src_txt = 'source: unknown (run with --metadata to identify sources)'
        txt = (f"Selected {f_sel:8.1f} Hz | peak {lv:6.1f} dBFS at {self.axis_v[k_t]:6.1f} "
               f"{self.unit} | robot ({x:.2f}, {y:.2f})\n{src_txt}")
        self.info.set_text(txt)
        print(txt.replace('\n', ' | '))
        self.fig.canvas.draw_idle()

    # ---------------- events ----------------

    def _toolbar_busy(self) -> bool:
        tb = getattr(self.fig.canvas, 'toolbar', None)
        return bool(tb is not None and getattr(tb, 'mode', ''))

    def _on_click(self, ev):
        if ev.button != 1 or ev.inaxes is None or self._toolbar_busy():
            return
        if ev.inaxes is self.axm and ev.xdata is not None:
            self.select_freq(float(ev.xdata))
        elif ev.inaxes is self.axs and ev.ydata is not None:
            self.select_freq(10 ** float(ev.ydata))

    def _on_text(self, text):
        try:
            self.select_freq(float(text))
        except ValueError:
            pass

    def _on_key(self, ev):
        if ev.key in ('right', 'left') and self.peaks.size and self.k_f is not None:
            if ev.key == 'right':
                nxt = self.peaks[self.peaks > self.k_f + 1]
                k = nxt[0] if nxt.size else self.peaks[0]
            else:
                prv = self.peaks[self.peaks < self.k_f - 1]
                k = prv[-1] if prv.size else self.peaks[-1]
            self.select_bin(int(k))
        elif ev.key == 's' and self.k_f is not None:
            path = self.out / f'explorer_{self.f_sel:.0f}Hz.png'
            self.fig.savefig(path, dpi=self.args.dpi)
            print(f"Saved {path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='acoustic_waterfall', description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('bag', type=Path, help='Bag directory (from ros2 bag record).')
    p.add_argument('--out', '-o', type=Path, default=None,
                   help='Output directory. Default: <bag>_analysis next to the bag.')
    t = p.add_argument_group('topics')
    t.add_argument('--audio-topic', default='/uma16/audio')
    t.add_argument('--pose-topic', default='/ground_truth/M3Pro/odom',
                   help='nav_msgs/Odometry, PoseWithCovarianceStamped (e.g. /amcl_pose) '
                        'or PoseStamped.')
    t.add_argument('--channel', type=int, default=0)
    t.add_argument('--samplerate', type=int, default=48000)
    b = p.add_argument_group('bands')
    b.add_argument('--band', nargs=2, type=float, action='append', metavar=('FMIN', 'FMAX'),
                   help='Frequency band in Hz; repeat for several bands.')
    b.add_argument('--metadata', type=Path, default=None,
                   help="Field metadata JSON (true source positions and tones).")
    b.add_argument('--band-halfwidth', type=float, default=50.0,
                   help='Half-width (Hz) of automatic per-source bands. Default: 50')
    v = p.add_argument_group('plots')
    v.add_argument('--axis', choices=['time', 'path'], default='time',
                   help='Depth axis of the waterfall / x-axis of the band plot: '
                        'time (s) or distance travelled (m). Default: time')
    v.add_argument('--t-start', type=float, default=None, help='Ignore data before (s).')
    v.add_argument('--t-end', type=float, default=None, help='Ignore data after (s).')
    v.add_argument('--f-min', type=float, default=60.0)
    v.add_argument('--f-max', type=float, default=10000.0)
    v.add_argument('--db-floor', type=float, default=-100.0)
    v.add_argument('--every', type=int, default=0,
                   help='Draw every N-th spectrum in the waterfall. Default: ~40 lines.')
    v.add_argument('--elev', type=float, default=28.0, help='3-D view elevation (deg).')
    v.add_argument('--azim', type=float, default=-62.0, help='3-D view azimuth (deg).')
    v.add_argument('--dpi', type=int, default=120)
    v.add_argument('--show', action='store_true',
                   help='Also open the plots in windows (the 3-D view can be rotated).')
    v.add_argument('--interactive', '-i', action='store_true',
                   help='Open the frequency explorer: click any frequency to see when '
                        'and where it was loudest and which source it belongs to.')
    v.add_argument('--snap-hz', type=float, default=15.0,
                   help='Explorer: a click snaps to the strongest frequency within '
                        '±this many Hz. Default: 15')
    return p


def main(argv=None) -> None:
    args = _parser().parse_args(argv)
    args.bag = args.bag.expanduser()
    if not args.bag.exists():
        sys.exit(f"ERROR: bag not found: {args.bag}")
    sources = []
    if args.metadata:
        try:
            sources = load_sources(args.metadata.expanduser())
        except (OSError, ValueError, KeyError) as e:
            sys.exit(f"ERROR: could not read metadata: {e}")
    bands = make_bands(args.band, sources, args.band_halfwidth)
    if not bands:
        sys.exit("ERROR: no bands. Give --band FMIN FMAX and/or --metadata.")

    out = (args.out or args.bag.parent / f'{args.bag.name}_analysis').expanduser()
    out.mkdir(parents=True, exist_ok=True)

    print(f"Reading {args.bag} …")
    t_a, chunks, t_p, xy_p = read_bag(args.bag, args.audio_topic, args.pose_topic, args.channel)
    print(f"  {len(t_a)} audio chunks of {chunks.shape[1]} samples, {len(t_p)} poses")
    drive = build_drive(t_a, chunks, t_p, xy_p, args.samplerate, args.t_start, args.t_end)
    print(f"  analysing {len(drive.t)} chunks over {drive.t[-1]:.1f} s, "
          f"{drive.path[-1]:.2f} m driven, resolution {drive.freqs[1]:.2f} Hz")

    levels = [band_levels(drive, b) for b in bands]
    peaks, dist = write_csvs(out, drive, bands, levels, sources)

    print("\nPeak of each band:")
    for b, k, lv, d in peaks:
        if lv < args.db_floor:
            print(f"  {b.label:32s} no signal (max {lv:.1f} dBFS, below --db-floor "
                  f"{args.db_floor:g})")
            continue
        extra = f", {d:.2f} m from S{b.source}" if d is not None else ''
        print(f"  {b.label:32s} {lv:7.1f} dBFS at t = {drive.t[k]:6.1f} s, "
              f"robot ({drive.xy[k, 0]:.2f}, {drive.xy[k, 1]:.2f}){extra}")

    plot_all(out, drive, bands, levels, peaks, dist, args)
    print(f"\nSaved to {out}/: waterfall_3d.png, bands_2d.png, band_levels.csv, peaks.csv")

    if args.interactive:
        import matplotlib.pyplot as plt
        print("\nFrequency explorer: click a frequency in the right-hand spectrum or the "
              "spectrogram; ←/→ = next/previous peak; s = save view; close the window to quit.")
        explorer = FrequencyExplorer(drive, sources, args, out)  # noqa: F841 (keep reference)
        plt.show()


if __name__ == '__main__':
    main()