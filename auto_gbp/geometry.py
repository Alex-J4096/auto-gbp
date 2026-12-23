"""Perspective in the 1600 x 900 reference frame, independent of capture size."""
from __future__ import annotations

from dataclasses import dataclass


DEFAULT_VANISHING_Y = -5 / .36
DEFAULT_SPAWN_Y = 33.7


@dataclass(frozen=True)
class LaneGeometry:
    line: float
    spacing: float
    origin: float = DEFAULT_VANISHING_Y

    def pitch(self, y):
        return self.spacing * (y - self.origin) / (self.line - self.origin)

    def note_width(self, y):
        # The original face-width calibration was 62.6 at a lane pitch of 43.
        return self.pitch(y) * (62.6 / 43)

    def lane(self, x, y):
        return (x - 800) / self.pitch(y) + 3


@dataclass(frozen=True)
class FrameGeometry:
    top_band: tuple[float, float]
    observation_y: float
    confirmation_y: float
    judgment_y: float
    pitch: float
    origin: float
    extra_ref: float = 0.0
    scale: float = 1.0

    def map_y(self, y: float) -> float:
        return self.extra_ref + y * self.scale

    @property
    def spawn_y(self) -> float:
        return self.map_y(DEFAULT_SPAWN_Y)


def _mumu_toolbar(args, width, height):
    """Return (extra_ref, scale) when a MuMu client window includes a top tab bar."""
    game_height = width * 9 / 16
    extra = height - game_height
    if (getattr(args, 'capture_backend', 'screen') == 'mumu'
            or args.crop or 'mumu' not in (args.title or '').casefold()
            or args.touch_size[0] * 9 != args.touch_size[1] * 16
            or not .015 <= extra / height <= .08):
        return None
    scale = game_height / height
    return 900 * extra / height, scale


def frame_geometry(args, width, height) -> FrameGeometry:
    """Map game-space vertical lines and lane pitch into window-space 900p coords."""
    toolbar = _mumu_toolbar(args, width, height)
    if toolbar is None:
        return FrameGeometry(
            top_band=(float(args.top_band[0]), float(args.top_band[1])),
            observation_y=float(args.observation_y),
            confirmation_y=float(args.confirmation_y or 0),
            judgment_y=float(args.judgment_y),
            pitch=float(args.lane_spacing),
            origin=DEFAULT_VANISHING_Y,
        )
    extra_ref, scale = toolbar
    map_y = lambda y: extra_ref + y * scale
    top_band = (map_y(args.top_band[0]), min(900.0, map_y(args.top_band[1])))
    obs_y = map_y(args.observation_y)
    conf_y = map_y(args.confirmation_y) if args.confirmation_y else 0.0
    judge_y = map_y(args.judgment_y)
    origin = extra_ref - 3 * scale
    key_pitch = (args.key_x[-1] - args.key_x[0]) / 6
    if args.region == 'bottom' or (args.observation_y == 160 and args.lane_spacing == 43):
        pitch = key_pitch * (obs_y - origin) / (judge_y - origin)
    else:
        pitch = float(args.lane_spacing)
    return FrameGeometry(
        top_band=top_band,
        observation_y=obs_y,
        confirmation_y=conf_y,
        judgment_y=judge_y,
        pitch=pitch,
        origin=origin,
        extra_ref=extra_ref,
        scale=scale,
    )


def lane_projection(args, width, height):
    """Pitch at the first line and vanishing point, including a MuMu tab bar."""
    geom = frame_geometry(args, width, height)
    return geom.pitch, geom.origin
