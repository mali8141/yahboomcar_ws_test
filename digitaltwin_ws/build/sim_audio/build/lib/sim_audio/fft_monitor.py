#!/usr/bin/env python3
"""
fft_monitor.py
==============
Live frequency-domain (FFT) monitor for the microphone stream on uma16/audio.

Works unchanged with both sources of uma16/audio:
  - sim_audio_publisher   (Gazebo digital twin)
  - uma16_audio_publisher (real UMA-16 array)

What it does per audio chunk
----------------------------
  uma16/audio (Float32MultiArray, [frames, channels])
      -> pick one channel
      -> Hann window
      -> real FFT (numpy.fft.rfft)
      -> amplitude spectrum in dBFS (a full-scale sine reads 0 dBFS)
      -> optional exponential averaging across chunks
      -> peak detection (local maxima, parabolic interpolation)
      -> per-source levels, if the field metadata is given

Frequency resolution = samplerate / chunk_size
                     = 48000 / 8192 ≈ 5.86 Hz with the default settings.

Outputs
-------
  audio_fft/spectrum_db       Float32MultiArray  full spectrum in dBFS, one value per
                                                 FFT bin (bin k = k * df Hz, df in
                                                 layout.dim[0].label)
  audio_fft/peak_freq         Float32            frequency of the strongest peak (Hz)
  audio_fft/peak_db           Float32            level of the strongest peak (dBFS)
  audio_fft/source_levels_db  Float32MultiArray  level of each known source (dBFS),
                                                 index = source index in the scene;
                                                 only with field_metadata set

Window (show_plot:=true)
------------------------
  Top:    live spectrum (log frequency axis), detected peaks labelled, and the
          expected tones of every source drawn as dashed lines (S0, S1, ...).
  Bottom: spectrogram (frequency over time, colour = level).

Parameters
----------
  audio_topic      Input topic.                                 Default: uma16/audio
  channel          Channel to analyse.                          Default: 0
  samplerate       Must match the publisher.                    Default: 48000
  averaging        EMA weight of the newest spectrum (0..1];
                   1.0 = no averaging.                          Default: 1.0
  peak_min_db      Peaks below this level are ignored.          Default: -100.0
  max_peaks        Number of peaks reported/labelled.           Default: 8
  field_metadata   Path to <field>_metadata.json; enables source
                   tone markers and per-source levels.          Default: ''
  show_plot        Open the matplotlib window.                  Default: true
  f_min, f_max     Displayed frequency range (Hz).              Default: 50, 10000
  history_s        Spectrogram length in seconds.               Default: 20.0
  db_floor         Lower limit of the colour/y scale (dBFS).    Default: -100.0

Usage
-----
  ros2 run sim_audio fft_monitor
  ros2 run sim_audio fft_monitor --ros-args \
      -p field_metadata:=$HOME/maps/missing_source_2_metadata.json
"""

from __future__ import annotations

import json
import os
import sys
import threading

import numpy as np
import rclpy
import rclpy.executors
from rclpy.node import Node
from std_msgs.msg import Float32, Float32MultiArray, MultiArrayDimension


_DBFS_FLOOR = -200.0  # value used for exact zeros


# ---------------------------------------------------------------------------
# Signal processing (pure functions, no ROS; tested offline)
# ---------------------------------------------------------------------------

def amplitude_spectrum_db(x: np.ndarray, samplerate: int):
    """Return (freqs, level_dbfs) of a Hann-windowed real FFT.

    Scaled so that a sine of peak amplitude A reads 20*log10(A) dBFS at its bin.
    """
    x = np.asarray(x, dtype=np.float64)
    n = x.size
    window = np.hanning(n)
    spec = np.fft.rfft(x * window)
    amp = 2.0 * np.abs(spec) / window.sum()
    amp[0] /= 2.0                      # DC is not doubled
    if n % 2 == 0:
        amp[-1] /= 2.0                 # Nyquist is not doubled
    with np.errstate(divide='ignore'):
        level = 20.0 * np.log10(amp)
    level[~np.isfinite(level)] = _DBFS_FLOOR
    freqs = np.fft.rfftfreq(n, d=1.0 / samplerate)
    return freqs, level


def find_peaks(freqs: np.ndarray, level_db: np.ndarray,
               min_db: float, max_peaks: int):
    """Local maxima above min_db, strongest first, as [(freq_hz, level_db), ...].

    The frequency of each peak is refined by parabolic interpolation over the
    peak bin and its two neighbours (in dB), which gives sub-bin accuracy.
    """
    l = level_db
    if l.size < 3:
        return []
    is_peak = (l[1:-1] > l[:-2]) & (l[1:-1] >= l[2:]) & (l[1:-1] >= min_db)
    idx = np.nonzero(is_peak)[0] + 1
    if idx.size == 0:
        return []
    idx = idx[np.argsort(l[idx])[::-1]][:max_peaks]
    df = freqs[1] - freqs[0]
    peaks = []
    for k in idx:
        a, b, c = l[k - 1], l[k], l[k + 1]
        denom = a - 2.0 * b + c
        p = 0.5 * (a - c) / denom if denom != 0.0 else 0.0
        p = float(np.clip(p, -0.5, 0.5))
        peaks.append((float(freqs[k] + p * df), float(b - 0.25 * (a - c) * p)))
    return peaks


def load_source_tones(metadata_path: str):
    """Read [[tone_hz, ...] per source] from a field _metadata.json.

    Each band is synthesised by the builder as one tone at its centre frequency.
    """
    with open(metadata_path) as f:
        meta = json.load(f)
    tones = []
    for src in meta.get('sources', []):
        tones.append([0.5 * (b['freq_min'] + b['freq_max']) for b in src.get('bands', [])])
    return tones


def source_levels(freqs: np.ndarray, level_db: np.ndarray, tones_per_source,
                  search_bins: int = 3):
    """Level of each source = strongest bin within ±search_bins of any of its tones."""
    df = freqs[1] - freqs[0]
    out = []
    for tones in tones_per_source:
        best = _DBFS_FLOOR
        for f in tones:
            k = int(round(f / df))
            lo, hi = max(k - search_bins, 0), min(k + search_bins + 1, level_db.size)
            if lo < hi:
                best = max(best, float(level_db[lo:hi].max()))
        out.append(best)
    return out


# ---------------------------------------------------------------------------
# ROS node
# ---------------------------------------------------------------------------

class FFTMonitor(Node):
    def __init__(self):
        super().__init__('fft_monitor')

        self.declare_parameter('audio_topic', 'uma16/audio')
        self.declare_parameter('channel', 0)
        self.declare_parameter('samplerate', 48000)
        self.declare_parameter('averaging', 1.0)
        self.declare_parameter('peak_min_db', -100.0)
        self.declare_parameter('max_peaks', 8)
        self.declare_parameter('field_metadata', '')
        self.declare_parameter('show_plot', True)
        self.declare_parameter('f_min', 50.0)
        self.declare_parameter('f_max', 10000.0)
        self.declare_parameter('history_s', 20.0)
        self.declare_parameter('db_floor', -100.0)

        topic             = self.get_parameter('audio_topic').value
        self.channel      = int(self.get_parameter('channel').value)
        self.samplerate   = int(self.get_parameter('samplerate').value)
        self.alpha        = float(np.clip(self.get_parameter('averaging').value, 1e-3, 1.0))
        self.peak_min_db  = float(self.get_parameter('peak_min_db').value)
        self.max_peaks    = int(self.get_parameter('max_peaks').value)
        meta_path         = os.path.expanduser(self.get_parameter('field_metadata').value)
        self.show_plot    = bool(self.get_parameter('show_plot').value)
        self.f_min        = float(self.get_parameter('f_min').value)
        self.f_max        = float(self.get_parameter('f_max').value)
        self.history_s    = float(self.get_parameter('history_s').value)
        self.db_floor     = float(self.get_parameter('db_floor').value)

        self.tones = []
        if meta_path:
            try:
                self.tones = load_source_tones(meta_path)
                desc = ', '.join(
                    f"S{i}: " + '/'.join(f"{t:.0f}" for t in ts) + ' Hz'
                    for i, ts in enumerate(self.tones))
                self.get_logger().info(f"Source tones from metadata — {desc}")
            except Exception as e:
                self.get_logger().warn(f"Could not read field_metadata '{meta_path}': {e}")

        self._lock = threading.Lock()
        self._avg_db = None          # averaged spectrum
        self.freqs = None
        self.latest = None           # (freqs, level_db, peaks, src_levels) for the plot
        self.chunk_dur = None        # seconds per chunk, from first message
        self._warned_channel = False

        self.create_subscription(Float32MultiArray, topic, self._audio_cb, 10)
        self._spec_pub  = self.create_publisher(Float32MultiArray, 'audio_fft/spectrum_db', 10)
        self._pf_pub    = self.create_publisher(Float32, 'audio_fft/peak_freq', 10)
        self._pdb_pub   = self.create_publisher(Float32, 'audio_fft/peak_db', 10)
        self._src_pub   = self.create_publisher(Float32MultiArray, 'audio_fft/source_levels_db', 10)

        self.get_logger().info(
            f"fft_monitor ready — channel {self.channel} of '{topic}', "
            f"averaging={self.alpha}, peak_min_db={self.peak_min_db}, "
            f"plot={'on' if self.show_plot else 'off'}")

    # ------------------------------------------------------------------

    def _audio_cb(self, msg: Float32MultiArray) -> None:
        data = np.asarray(msg.data, dtype=np.float32)
        n_ch = int(msg.layout.dim[1].size) if len(msg.layout.dim) >= 2 else 1
        if n_ch < 1 or data.size == 0 or data.size % n_ch != 0:
            self.get_logger().warn('Malformed audio message; skipped.',
                                   throttle_duration_sec=5.0)
            return
        frames = data.reshape(-1, n_ch)
        ch = self.channel
        if ch >= n_ch:
            if not self._warned_channel:
                self.get_logger().warn(f"channel={ch} but message has {n_ch}; using 0.")
                self._warned_channel = True
            ch = 0

        freqs, level = amplitude_spectrum_db(frames[:, ch], self.samplerate)

        # Exponential averaging (in dB), reset if the chunk length changes.
        if self._avg_db is None or self._avg_db.shape != level.shape:
            self._avg_db = level
            self.get_logger().info(
                f"First chunk: {frames.shape[0]} samples → {level.size} bins, "
                f"resolution {freqs[1]:.2f} Hz")
        else:
            self._avg_db = self.alpha * level + (1.0 - self.alpha) * self._avg_db
        level = self._avg_db

        peaks = find_peaks(freqs, level, self.peak_min_db, self.max_peaks)
        src = source_levels(freqs, level, self.tones) if self.tones else []

        # --- Publish ---
        spec = Float32MultiArray()
        spec.layout.dim = [MultiArrayDimension(
            label=f"df={freqs[1]:.6f}Hz", size=int(level.size), stride=int(level.size))]
        spec.data = level.astype(np.float32).tolist()
        self._spec_pub.publish(spec)
        if peaks:
            self._pf_pub.publish(Float32(data=peaks[0][0]))
            self._pdb_pub.publish(Float32(data=peaks[0][1]))
        if src:
            m = Float32MultiArray()
            m.layout.dim = [MultiArrayDimension(label='source', size=len(src), stride=len(src))]
            m.data = [float(v) for v in src]
            self._src_pub.publish(m)

        with self._lock:
            self.freqs = freqs
            self.chunk_dur = frames.shape[0] / self.samplerate
            self.latest = (freqs, level.copy(), peaks, src)

    def snapshot(self):
        with self._lock:
            return self.latest, self.chunk_dur


# ---------------------------------------------------------------------------
# Live window (runs in the main thread; ROS spins in a background thread)
# ---------------------------------------------------------------------------

def run_plot(node: FFTMonitor) -> None:
    import matplotlib.pyplot as plt
    from matplotlib.animation import FuncAnimation

    fig, (ax_s, ax_g) = plt.subplots(2, 1, figsize=(10, 7),
                                     gridspec_kw={'height_ratios': [1, 1.2]})
    fig.canvas.manager.set_window_title('fft_monitor — uma16/audio')
    colors = plt.rcParams['axes.prop_cycle'].by_key()['color']

    ax_s.set_xscale('log')
    ax_s.set_xlim(node.f_min, node.f_max)
    ax_s.set_ylim(node.db_floor, 5)
    ax_s.set_xlabel('Frequency (Hz)')
    ax_s.set_ylabel('Level (dBFS)')
    ax_s.grid(True, which='both', alpha=0.3)
    (line,) = ax_s.plot([], [], lw=1.0, color='0.2')
    peak_pts, = ax_s.plot([], [], 'v', color='tab:red', ms=6)
    peak_txt = []
    status = ax_s.text(0.01, 0.97, 'waiting for uma16/audio …', transform=ax_s.transAxes,
                       va='top', fontsize=9, family='monospace')

    for i, tones in enumerate(node.tones):
        c = colors[i % len(colors)]
        for j, f in enumerate(tones):
            ax_s.axvline(f, color=c, ls='--', lw=0.8, alpha=0.7,
                         label=f'S{i} tones' if j == 0 else None)
    if node.tones:
        ax_s.legend(loc='upper right', fontsize=8)

    ax_g.set_xlabel('Time (s, newest at right)')
    ax_g.set_ylabel('Frequency (Hz)')
    state = {'img': None, 'buf': None, 'fmask': None}

    def init_spectrogram(freqs, chunk_dur):
        fmask = (freqs >= node.f_min) & (freqs <= node.f_max)
        n_cols = max(int(node.history_s / chunk_dur), 10)
        buf = np.full((int(fmask.sum()), n_cols), node.db_floor, dtype=np.float32)
        f_sel = freqs[fmask]
        img = ax_g.imshow(buf, aspect='auto', origin='lower', cmap='magma',
                          vmin=node.db_floor, vmax=0,
                          extent=[-n_cols * chunk_dur, 0, f_sel[0], f_sel[-1]])
        fig.colorbar(img, ax=ax_g, label='dBFS')
        state.update(img=img, buf=buf, fmask=fmask)

    def update(_frame):
        latest, chunk_dur = node.snapshot()
        if latest is None:
            return
        freqs, level, peaks, src = latest
        line.set_data(freqs[1:], level[1:])
        vis = [(f, d) for f, d in peaks if node.f_min <= f <= node.f_max]
        peak_pts.set_data([f for f, _ in vis], [d for _, d in vis])
        for t in peak_txt:
            t.remove()
        peak_txt.clear()
        for f, d in vis[:6]:
            peak_txt.append(ax_s.annotate(f'{f:.0f} Hz', (f, d), textcoords='offset points',
                                          xytext=(0, 8), ha='center', fontsize=8))
        txt = f"peak: {peaks[0][0]:7.1f} Hz  {peaks[0][1]:6.1f} dBFS" if peaks else 'no peaks'
        if src:
            txt += '   |   ' + '  '.join(f"S{i}: {v:6.1f} dB" for i, v in enumerate(src))
        status.set_text(txt)

        if state['img'] is None:
            init_spectrogram(freqs, chunk_dur)
        buf = state['buf']
        buf[:, :-1] = buf[:, 1:]
        buf[:, -1] = np.maximum(level[state['fmask']], node.db_floor)
        state['img'].set_data(buf)

    _anim = FuncAnimation(fig, update, interval=100, cache_frame_data=False)  # noqa: F841
    fig.tight_layout()
    plt.show()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(args=None) -> None:
    rclpy.init(args=args)
    node = FFTMonitor()
    executor = rclpy.executors.SingleThreadedExecutor()
    executor.add_node(node)

    try:
        if node.show_plot:
            spin = threading.Thread(target=executor.spin, daemon=True)
            spin.start()
            try:
                run_plot(node)          # blocks until the window is closed
            except Exception as e:      # e.g. no display / matplotlib missing
                node.get_logger().error(f"Plot unavailable ({e}); continuing headless.")
                spin.join()
        else:
            executor.spin()
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        pass
    finally:
        executor.shutdown()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
