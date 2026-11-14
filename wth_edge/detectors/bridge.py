"""Bridge position from the angle of the bascule leaf.

``measure_angle`` started as the old ``wth-inference-training/src/bridge.py`` logic: Canny
edges in the leaf box, probabilistic Hough lines, and the longest line's angle from
horizontal (0 = deck flat, 90 = vertical). A week of clips from the window showed three
ways that goes wrong, and the fixes are here:

* Hough finds "lines" through tree texture at any angle: forty edge pixels anywhere along a
  hundred-pixel stretch are enough. So a steep line only counts when most of its length
  lies on edges that run the same way as the line (``line_support``).
* A lamp post or a pole in the box is a real steep line. ``StaticEdges`` remembers the
  edges that are always in the box, by direction, and a steep line lying on those is
  furniture, not a leaf. (At night a lit lamp post in the far-leaf box read as a leaf
  raised to 90 degrees, hundreds of times.)
* A raised leaf has a flat top edge, and the horizon is still behind it, so the longest
  line flipped between 85 and 0 degrees while the leaf stood still. A steep line that
  passed the two tests above wins over a longer flat one, and a flat line only counts as
  "down" while the box still shows its usual furniture (``closed_seen_min``).

``BridgeTracker`` turns a noisy stream of angles into the web app's positions: closed,
opening, open, closing or unknown.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

# The old detector's pixel parameters were tuned on 1280x720 frames.
REF_WIDTH = 1280
# Edge directions are kept in bins of 15 degrees (0..180: a line has no heading).
BINS = 12


@dataclass
class AngleReading:
    angle_deg: float
    # The chosen line in frame fractions (x1, y1, x2, y2), for the overlay. None when the
    # box reads "down" from its usual scene alone, with no flat line to show.
    line: tuple[float, float, float, float] | None
    length_px: float


@dataclass
class LeafEdges:
    """The edges of one leaf box: where they are and which way each runs.

    Two edge maps. The lines come from the usual Canny thresholds. The reference
    (``StaticEdges``) is kept on a more sensitive map (``static_canny_scale``), so a faint
    post that only now and then makes the usual map is still known to be furniture.
    """

    edges: np.ndarray            # Canny, uint8
    dirs: np.ndarray             # per pixel: the way the edge runs, 0..179 degrees, -1 where there is none
    soft_bins: np.ndarray        # on the sensitive edge map: the direction as a bin, -1 for none
    box: tuple[int, int, int, int, float]   # x1, y1, x2, y2 in the frame, and width / REF_WIDTH
    _near: np.ndarray | None = None

    @property
    def near(self) -> np.ndarray:
        """(BINS, h, w): True within a pixel or so of a sensitive edge running in that
        direction bin (an edge wanders a pixel between frames). For the reference."""
        if self._near is None:
            import cv2

            k = max(3, int(round(3 * self.box[4])) | 1)
            kernel = np.ones((k, k), np.uint8)
            self._near = np.stack([cv2.dilate((self.soft_bins == b).astype(np.uint8), kernel)
                                   for b in range(BINS)]) > 0
        return self._near


def _with_neighbours(per_bin: np.ndarray) -> np.ndarray:
    return per_bin | np.roll(per_bin, 1, axis=0) | np.roll(per_bin, -1, axis=0)


class StaticEdges:
    """The edges that are always in a leaf box, learned slowly from the box itself.

    Every ``static_every_s`` the box's edges are folded into a running average per edge
    direction, with a time constant of ``static_tau_s`` (an hour). An edge counts as static
    once it has been there for ``static_share`` of that time, so an opening, which lasts
    minutes, never becomes furniture. While cars are crossing the bridge is certainly down,
    and the average follows the scene much faster (``static_fast_tau_s``): sun and cloud, a
    lamp coming on at dusk. The first ``static_warmup`` samples, a second apart, are a plain
    mean and the reference is usable after them (the bridge is taken to be down at a start;
    were it up, the leaf fades out of the reference as the average moves on).

    Pure, like the trackers: fed with the frame time, no clock of its own.
    """

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._acc: np.ndarray | None = None   # (BINS, h, w) float32
        self._n = 0
        self._last: float | None = None
        self._key: tuple | None = None
        # (BINS, h, w) bool, neighbouring bins included: furniture, and the usual scene.
        self.furniture: np.ndarray | None = None
        self._usual: np.ndarray | None = None
        self._expect = 0.0   # how many edge pixels the usual scene shows, on average

    def due(self, t: float) -> bool:
        if self._last is None or t < self._last:
            return True
        # The first samples come a second apart, so a start is not blind for long.
        every = self.cfg.static_every_s if self._n >= self.cfg.static_warmup else min(1.0, self.cfg.static_every_s)
        return t - self._last >= every

    def learn(self, t: float, found: LeafEdges, sure_down: bool = False) -> None:
        """Fold one frame's edges in, if a sample is due. ``sure_down``: cars are crossing,
        so whatever is in the box now is furniture and is learned quickly. A box moved in
        the panel (another pixel rectangle) starts over."""
        if found.box != self._key or self._acc is None:
            self._acc, self._n, self._last, self._key = None, 0, None, found.box
            self.furniture = self._usual = None
            self._expect = 0.0
        if not self.due(t):
            return
        cfg = self.cfg
        seen = found.near.astype(np.float32)
        tau = cfg.static_fast_tau_s if sure_down else cfg.static_tau_s
        alpha = 1.0 / (self._n + 1) if self._n < cfg.static_warmup else min(1.0, cfg.static_every_s / max(tau, 1.0))
        self._acc = seen if self._acc is None else self._acc + alpha * (seen - self._acc)
        self._n += 1
        self._last = t
        self.furniture = _with_neighbours(self._acc >= cfg.static_share)
        self._usual = _with_neighbours(self._acc >= cfg.usual_share)
        self._expect += alpha * (self._usual_showing(found) - self._expect)

    @property
    def ready(self) -> bool:
        return self.furniture is not None and self._n >= self.cfg.static_warmup

    def _usual_showing(self, found: LeafEdges) -> int:
        ys, xs = np.nonzero(found.soft_bins >= 0)
        return int(np.count_nonzero(self._usual[found.soft_bins[ys, xs], ys, xs]))

    def still_there(self, found: LeafEdges) -> float | None:
        """How much of the usual scene this frame still shows, 0 to 1 (None: no reference
        yet, or nothing lasting in the box). Near 1 with the bridge down; a raised leaf
        covers the background and takes the deck's own edges away."""
        if not self.ready or found.box != self._key or self._expect < 1.0:
            return None
        return min(1.0, self._usual_showing(found) / self._expect)


def _bins_of(edges: np.ndarray, along: np.ndarray) -> np.ndarray:
    bins = (along // (180.0 / BINS)).astype(np.int8) % BINS
    bins[edges == 0] = -1
    return bins


def leaf_edges(frame: np.ndarray, roi, cfg) -> LeafEdges | None:
    """The edge maps of a leaf box, with the direction each edge runs in."""
    import cv2

    h, w = frame.shape[:2]
    x1, y1, x2, y2 = roi.to_pixels(w, h)
    if x2 - x1 < 4 or y2 - y1 < 4:
        return None
    crop = frame[y1:y2, x1:x2]
    gray = crop if crop.ndim == 2 else cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_16S, 0, 1, ksize=3)
    # In the dark a raised leaf is a faint silhouette, far below the daytime thresholds.
    # They come down with the box's typical gradient (its median: lamps don't move it).
    typical = float(np.median(np.abs(gx[::2, ::2]).astype(np.int32) + np.abs(gy[::2, ::2])))
    dim = min(1.0, max(cfg.dim_scale_min, typical / max(cfg.dim_gradient, 1.0)))
    low, high = cfg.canny_low * dim, cfg.canny_high * dim
    edges = cv2.Canny(gx, gy, low, high)
    soft = cv2.Canny(gx, gy, low * cfg.static_canny_scale, high * cfg.static_canny_scale)
    # An edge runs across its gradient. Image coordinates, like the Hough lines below.
    along = (np.degrees(np.arctan2(gy.astype(np.float32), gx.astype(np.float32))) + 90.0) % 180.0
    dirs = along.astype(np.int16)
    dirs[edges == 0] = -1
    return LeafEdges(edges, dirs, _bins_of(soft, along), (x1, y1, x2, y2, w / REF_WIDTH))


# Points sampled along a line when asking how much of it lies on something.
SAMPLES = 48
# How far an edge's direction may be from a line's for the edge to belong to the line...
DIR_TOL = 22.5
# ...and how far to its side, in pixels (a Hough line is a pixel or so off the edge it found).
SIDEWAYS = (-1.0, 0.0, 1.0)
# A line is a barrier arm when it passes this close to the arm's pivot and ends within
# this distance of it, both as shares of the arm's length.
ARM_OFF = 0.1
ARM_REACH = 1.15


def _points(lines: np.ndarray, shape: tuple[int, int], offset: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    """SAMPLES points along each line (x1, y1, x2, y2), ``offset`` pixels to its side."""
    u = np.linspace(0.0, 1.0, SAMPLES)[None, :]
    dx, dy = lines[:, 2:3] - lines[:, 0:1], lines[:, 3:4] - lines[:, 1:2]
    n = np.maximum(np.hypot(dx, dy), 1e-6)
    xs = lines[:, 0:1] + dx * u - offset * dy / n
    ys = lines[:, 1:2] + dy * u + offset * dx / n
    return (np.clip(np.rint(ys).astype(int), 0, shape[0] - 1), np.clip(np.rint(xs).astype(int), 0, shape[1] - 1))


def _shares(masks: np.ndarray, lines: np.ndarray, bins: np.ndarray) -> np.ndarray:
    """For each line, the share of it lying on ``masks[its bin]``."""
    ys, xs = _points(lines, masks.shape[1:])
    return masks[bins[:, None], ys, xs].mean(axis=1)


def _support(dirs: np.ndarray, lines: np.ndarray, headings: np.ndarray) -> np.ndarray:
    """For each line, the share of it that lies on (or a pixel beside) an edge running the
    line's way, within DIR_TOL degrees."""
    on = np.zeros((len(lines), SAMPLES), bool)
    for offset in SIDEWAYS:
        ys, xs = _points(lines, dirs.shape, offset)
        there = dirs[ys, xs].astype(np.float64)
        apart = np.abs(there - headings[:, None])
        on |= (there >= 0) & (np.minimum(apart, 180.0 - apart) <= DIR_TOL)
    return on.mean(axis=1)


def _is_arm(lines: np.ndarray, length: np.ndarray, arms) -> np.ndarray:
    """Lines that are a barrier arm: they point at an arm's pivot and end within its reach.
    ``arms``: (pivot x, pivot y, arm length) in the box's pixels."""
    out = np.zeros(len(lines), bool)
    for ax, ay, reach in arms:
        d1 = np.hypot(lines[:, 0] - ax, lines[:, 1] - ay)
        d2 = np.hypot(lines[:, 2] - ax, lines[:, 3] - ay)
        off = np.abs((lines[:, 2] - lines[:, 0]) * (ay - lines[:, 1])
                     - (lines[:, 3] - lines[:, 1]) * (ax - lines[:, 0])) / np.maximum(length, 1e-6)
        out |= (off <= ARM_OFF * reach) & (np.maximum(d1, d2) <= ARM_REACH * reach)
    return out


def measure_edges(found: LeafEdges, frame_size: tuple[int, int], cfg,
                  static: StaticEdges | None = None, arms=()) -> AngleReading | None:
    """The leaf's line in a box's edges: the longest steep line that is a real edge and not
    furniture, else the longest flat line. ``static`` is the box's reference, once ready.
    ``arms``: the barrier arms in or beside the box, as (pivot x, pivot y, length) in the
    box's pixels. An arm swinging up leans like a leaf for a few seconds."""
    import cv2

    x1, y1, _x2, _y2, k = found.box
    w, h = frame_size
    # Scale the pixel parameters rather than the image: upscaling blurs the edges away.
    lines = cv2.HoughLinesP(found.edges, rho=1, theta=np.pi / 180, threshold=max(8, int(cfg.hough_threshold * k)),
                            minLineLength=max(8, int(cfg.min_line_px * k)), maxLineGap=max(3, int(10 * k)))
    if lines is None:
        return None
    lines = np.asarray(lines).reshape(-1, 4).astype(np.float64)  # (N,1,4) in OpenCV 4, (N,4) in 5
    dx, dy = lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1]
    length = np.hypot(dx, dy)
    heading = np.degrees(np.arctan2(dy, dx)) % 180.0
    angle = np.minimum(heading, 180.0 - heading)
    usable = angle <= cfg.max_line_deg
    best = None
    steep = np.flatnonzero(usable & (angle > cfg.closed_max_deg) & (length >= cfg.steep_min_px * k))
    if steep.size:
        bins = (heading[steep] // (180.0 / BINS)).astype(int) % BINS
        # Hough joins up bits of texture: a leaf's edge is one edge, running the line's way.
        ok = _support(found.dirs, lines[steep], heading[steep]) >= cfg.line_support
        if arms and ok.any():
            ok[ok] = ~_is_arm(lines[steep][ok], length[steep][ok], arms)
        if static is not None and ok.any():
            # A pole, a lamp post: it is always there.
            ok[ok] = _shares(static.furniture, lines[steep][ok], bins[ok]) < cfg.static_line_share
        if ok.any():
            best = int(steep[ok][np.argmax(length[steep][ok])])
    if best is None:
        flat = np.flatnonzero(usable & (angle <= cfg.closed_max_deg))
        # No leaf line. That means "down" if the usual scene is there, flat line or not. If
        # it isn't, there is no reading: at night a raised leaf is often too dim to give a
        # line, but it still hides what is behind it and the deck's own edges are gone.
        seen = static.still_there(found) if static is not None else None
        if seen is not None and seen < cfg.closed_seen_min:
            return None
        if not flat.size:
            return None if seen is None else AngleReading(0.0, None, 0.0)
        best = int(flat[np.argmax(length[flat])])
    lx1, ly1, lx2, ly2 = lines[best]
    return AngleReading(float(angle[best]), ((x1 + lx1) / w, (y1 + ly1) / h, (x1 + lx2) / w, (y1 + ly2) / h),
                        float(length[best]) / k)


def measure_angle(frame: np.ndarray, roi, cfg, static: StaticEdges | None = None, arms=()) -> AngleReading | None:
    found = leaf_edges(frame, roi, cfg)
    if found is None:
        return None
    return measure_edges(found, (frame.shape[1], frame.shape[0]), cfg, static, arms)


class BridgeTracker:
    """Smooths angles and decides the position, with a hold time against flicker."""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._angles: deque[tuple[float, float]] = deque()   # (t, angle)
        self._seen: deque[tuple[float, bool]] = deque()       # (t, found a line)
        self.position = "unknown"
        self.since: float | None = None
        self._candidate: str | None = None
        self._candidate_since = 0.0
        self._last_found: float | None = None
        self.angle: float | None = None
        self.line: tuple[float, float, float, float] | None = None
        # A leaning leaf line (between closed_max_deg and upright_deg) has been seen since
        # the box last read closed. Until then an upright line is not taken for a leaf.
        self.leaned = False

    def _zone(self, angle: float) -> str:
        if angle <= self.cfg.closed_max_deg:
            return "closed"
        if angle >= self.cfg.open_min_deg:
            return "open"
        return "moving"

    def _rate(self) -> float:
        """Degrees per second over the smoothing window (least squares slope)."""
        if len(self._angles) < 3:
            return 0.0
        ts = np.array([t for t, _ in self._angles])
        ys = np.array([a for _, a in self._angles])
        if np.ptp(ts) < 0.3:
            return 0.0
        return float(np.polyfit(ts - ts[0], ys, 1)[0])

    def update(self, t: float, reading: AngleReading | None) -> str | None:
        """Feed one measurement. Returns the new position when it changes."""
        cfg = self.cfg
        if reading is not None and reading.angle_deg >= cfg.upright_deg and not self.leaned:
            # Upright out of nowhere. A leaf leans on its way up; a post that a cloud shadow
            # or a lamp just made visible is upright from the first frame. No reading.
            reading = None
        self._seen.append((t, reading is not None))
        while self._seen and t - self._seen[0][0] > cfg.smooth_s:
            self._seen.popleft()
        if reading is not None:
            self._last_found = t
            self._angles.append((t, reading.angle_deg))
            self.line = reading.line
        while self._angles and t - self._angles[0][0] > cfg.smooth_s:
            self._angles.popleft()

        if self._last_found is None or t - self._last_found > cfg.lost_s:
            target = "unknown"
            self.angle, self.line = None, None
        elif not self._angles:
            return None  # a short gap: keep what we had
        else:
            self.angle = statistics.median(a for _, a in self._angles)
            leaning = sum(1 for _, a in self._angles if cfg.closed_max_deg < a < cfg.upright_deg)
            if leaning >= 3 and cfg.closed_max_deg < self.angle < cfg.upright_deg:
                self.leaned = True
            zone = self._zone(self.angle)
            if zone != "moving":
                target = zone
            else:
                rate = self._rate()
                if rate >= cfg.min_rate_deg_s:
                    target = "opening"
                elif rate <= -cfg.min_rate_deg_s:
                    target = "closing"
                elif self.position in ("opening", "closing"):
                    target = self.position
                elif self.position == "closed":
                    target = "opening"
                elif self.position == "open":
                    target = "closing"
                else:
                    target = "unknown"

        if target == self.position:
            self._candidate = None
            return None
        if target != self._candidate:
            self._candidate, self._candidate_since = target, t
        # Losing the line is not worth waiting on; everything else must hold.
        if target == "unknown" or t - self._candidate_since >= cfg.hold_s or self.position == "unknown" and self.since is None:
            self.position, self.since, self._candidate = target, t, None
            if target == "closed":
                self.leaned = False
            return target
        return None

    @property
    def rate(self) -> float:
        return round(self._rate(), 2)

    @property
    def confidence(self) -> float:
        if self.position == "unknown" or not self._seen:
            return 0.0
        return round(sum(1 for _, ok in self._seen if ok) / len(self._seen), 2)

    def state(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "confidence": self.confidence,
            "angle_deg": None if self.angle is None else round(self.angle, 1),
            "since": self.since,
            "line": None if self.line is None else [round(v, 4) for v in self.line],
        }
