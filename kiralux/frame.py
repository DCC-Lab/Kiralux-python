"""Pure frame decoding and polarimetry for the Kiralux CS505MUP1.

No USB, no PyHardwareLibrary — just numpy. These are shared by every driver
variant (``Kiralux``, ``KiraluxDevice``, ``KiraluxCameraDevice``): they turn the
raw bytes read off endpoint 0x83 into a :class:`PolarFrame` and compute its
polarimetric views.
"""
from __future__ import annotations

from functools import cached_property

import numpy as np

# Image framing on endpoint 0x83: the stream is a sequence of 16384-byte packets.
#
#   packet 0  : 0x90 0x90 <seq16> | tag list (TSI, FCNT, PCKH, PCKL, IFMT, IOFF, ENDT;
#               8 bytes each) | pixels, up to the end of the packet
#   packet n  : 0x90 0x90 <seq16> | 16380 bytes of pixels
#
# Once the headers are stripped (60 bytes on packet 0, 4 on the others) the pixels are
# one continuous 12-bit packed stream: a triplet may straddle two packets, and the last
# byte of a packet is pixel data (not padding).
HEADER_SIZE = 16384                  # packet 0 (tags + first pixels)
BLOCK_SIZE = 16384                   # every packet
PACKET_HEADER = 4
PACKET_DATA = BLOCK_SIZE - PACKET_HEADER
TAG_SIZE = 8
END_TAG = b"ENDT"
FRAME_HEADER = 60                    # packet 0: magic (4) + seven 8-byte tags
FRAME_START = b"\x90\x90\x00\x00TSI\x00"   # how packet 0 of a frame begins (packet 0, then the first tag)


def stream_size(width: int, height: int) -> int:
    """Bytes the camera streams for one frame: whole packets, headers included."""
    need = width * height * 3 // 2
    first = BLOCK_SIZE - FRAME_HEADER
    return BLOCK_SIZE * (1 + max(0, -(-(need - first) // PACKET_DATA)))


def triplets(raw: np.ndarray) -> np.ndarray:
    """Unpack 12-bit Mono12p bytes (2 pixels per 3 bytes) into uint16 pixels."""
    b = raw[: raw.size // 3 * 3].reshape(-1, 3).astype(np.uint16)
    out = np.empty(b.shape[0] * 2, np.uint16)
    out[0::2] = b[:, 0] | ((b[:, 1] & 0x0F) << 8)
    out[1::2] = (b[:, 1] >> 4) | (b[:, 2] << 4)
    return out


def unpack_mosaic(data: bytes, width: int, height: int) -> np.ndarray:
    """Unpack a 12-bit Mono12p frame into a (height, width) uint16 mosaic.

    Packet 0 carries a tag list followed by the first pixels; the other packets carry
    a 4-byte header followed by pixels. Missing pixels are zero-padded.
    """
    raw = np.frombuffer(data, np.uint8)
    tags_end = bytes(raw[:BLOCK_SIZE]).find(END_TAG)
    start = tags_end + TAG_SIZE if tags_end >= 0 else PACKET_HEADER
    payload = [raw[start:BLOCK_SIZE]] + [raw[offset + PACKET_HEADER: offset + BLOCK_SIZE]
                                         for offset in range(BLOCK_SIZE, raw.size, BLOCK_SIZE)]
    pixels = triplets(np.concatenate(payload))
    need = width * height
    if pixels.size < need:
        pixels = np.concatenate([pixels, np.zeros(need - pixels.size, np.uint16)])
    return pixels[:need].reshape(height, width)


def hsv_to_rgb(h: np.ndarray, s: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Vectorized HSV (each 0..1) -> RGB uint8 image."""
    h6 = (h % 1.0) * 6.0
    c = v * s
    x = c * (1 - np.abs(h6 % 2 - 1))
    z = np.zeros_like(c)
    i = h6.astype(int) % 6
    r = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5], [c, x, z, z, x, c])
    g = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5], [x, c, c, x, z, z])
    b = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5], [z, z, x, c, c, x])
    m = v - c
    return (np.clip(np.stack([r + m, g + m, b + m], axis=-1), 0, 1) * 255).astype(np.uint8)


IMAGES = ("mosaic", "I0", "I45", "I90", "I135", "S0", "DoLP", "AoLP")

DARK = 0.1                              # AoLP/DoLP are not meaningful where S0 is under this fraction of a reference brightness
FULL_12_BIT, FULL_16_BIT = 4095, 65535  # save() uses the whole 16-bit scale: 4095 ADU is written as 65535
CHANNEL_NAMES = ("I0", "I45", "I90", "I135")


class PolarFrame:
    """A raw 2x2 polarization mosaic with lazily-computed polarimetric views.

    Sony IMX250MZR super-pixel layout (top-left origin):  [ 90  45 / 135  0 ].

    The picture-making and file-saving methods (:meth:`color_image`, :meth:`dolp_image`,
    :meth:`save`) need pillow (``pip install pillow``), imported lazily inside them so
    that building a frame and reading its polarimetric views never requires it.
    """

    def __init__(self, mosaic: np.ndarray):
        self.mosaic = mosaic

    @classmethod
    def from_channels(cls, i0, i45, i90, i135) -> "PolarFrame":
        """Build a frame directly from four already-separated analyser channels (e.g.
        downsampled views for a live preview), bypassing mosaic decoding. ``.mosaic``
        (and anything derived from it, like ``.image("mosaic")``) is unavailable on a
        frame built this way.
        """
        frame = cls.__new__(cls)
        frame.mosaic = None
        frame.raw_channels = (i0, i45, i90, i135)   # pre-seeds the cached_property
        return frame

    @classmethod
    def average(cls, mosaics) -> "PolarFrame":
        """Average several raw mosaics (e.g. consecutive frames of a stream) in float32,
        as one frame -- for more photons/less noise than any single frame."""
        total = np.zeros(mosaics[0].shape, np.float32)
        for mosaic in mosaics:
            total += mosaic
        return cls(total / len(mosaics))

    def __array__(self, dtype=None):
        return self.mosaic if dtype is None else self.mosaic.astype(dtype)

    def __repr__(self):
        h, w = self.mosaic.shape
        return f"<PolarFrame {w}x{h} uint12>"

    @property
    def shape(self):
        return self.mosaic.shape

    def image(self, name: str) -> np.ndarray:
        """One 2D image of the frame, picked by name from :data:`IMAGES`, like a frame of a standard camera.

        ``mosaic`` is the full-size uint16 mosaic and ``I0`` ... ``I135`` the uint16 analyser images
        (half-size views, no copy). ``S0``, ``DoLP`` and ``AoLP`` (degrees) are half-size float32.
        """
        if name == "mosaic":
            return self.mosaic
        if name in IMAGES[1:5]:
            return self.raw_channels[IMAGES.index(name) - 1]
        if name == "S0":
            return self.s0
        if name == "DoLP":
            return self.dolp
        if name == "AoLP":
            return self.aolp
        raise ValueError(f"unknown image {name!r}: choose one of {IMAGES}")

    @cached_property
    def raw_channels(self):
        """The four analyser images (I0, I45, I90, I135) as uint16 views of the mosaic.

        Half-resolution, with a stride of 2 in each direction: no copy, no conversion,
        they share the mosaic's memory (and are overwritten if it is).
        """
        m = self.mosaic
        m = m[: m.shape[0] & ~1, : m.shape[1] & ~1]
        return (m[1::2, 1::2], m[0::2, 1::2], m[0::2, 0::2], m[1::2, 0::2])

    @cached_property
    def channels(self):
        """The four analyser images (I0, I45, I90, I135), half-resolution, as float32."""
        return tuple(c.astype(np.float32) for c in self.raw_channels)

    @cached_property
    def stokes(self):
        """Linear Stokes parameters (S0, S1, S2)."""
        i0, i45, i90, i135 = self.channels
        return (i0 + i45 + i90 + i135) / 2.0, i0 - i90, i45 - i135

    @property
    def s0(self):
        return self.stokes[0]

    @cached_property
    def sharpness(self):
        """A focus score: the RMS gradient of the intensity S0, in percent of its mean.

        Highest when the picture is in focus. Dividing by the mean makes it independent
        of the lamp and of the exposure; S0 (the sum of the four analysers) rather than
        the mosaic, so the polarization pattern of neighbouring pixels does not count as
        detail. Differences are taken two pixels apart (Brenner), which responds to real
        detail more than to pixel noise. Compare values of one scene only.
        """
        s0 = self.s0
        gx = s0[:, 2:] - s0[:, :-2]
        gy = s0[2:, :] - s0[:-2, :]
        energy = float(np.mean(gx * gx)) + float(np.mean(gy * gy))
        return 100.0 * energy ** 0.5 / max(float(s0.mean()), 1e-6)

    @property
    def dolp(self):
        s0, s1, s2 = self.stokes
        return np.hypot(s1, s2) / np.maximum(s0, 1e-6)

    @property
    def aolp(self):
        s0, s1, s2 = self.stokes
        return np.degrees(0.5 * np.arctan2(s2, s1))

    @property
    def falsecolor(self) -> np.ndarray:
        s0, s1, s2 = self.stokes
        dolp = np.clip(np.hypot(s1, s2) / np.maximum(s0, 1e-6), 0, 1)
        hue = (0.5 * np.arctan2(s2, s1) + np.pi / 2) / np.pi
        lo, hi = np.percentile(s0, [1, 99])
        value = np.clip((s0 - lo) / max(hi - lo, 1e-6), 0, 1)
        return hsv_to_rgb(hue, dolp, value)

    # -- picture-making and saving (need pillow; imported lazily) ----------------- #
    @staticmethod
    def circular_mean_std_deg(angles_deg, period=180.0):
        """Mean/std of an angle that wraps every `period` degrees (AoLP wraps at 180).

        Not tied to any one frame -- a plain circular-statistics helper, kept here for
        discoverability alongside the rest of the polarimetry.
        """
        theta = np.radians(angles_deg) * (360.0 / period)
        mean_vec = np.exp(1j * theta).mean()
        mean_deg = np.degrees(np.angle(mean_vec)) * (period / 360.0)
        r = np.clip(np.abs(mean_vec), 1e-9, 1.0)
        std_deg = np.degrees(np.sqrt(-2 * np.log(r))) * (period / 360.0)
        return mean_deg, std_deg

    def lit_mask(self, top=None):
        """Pixels bright enough for AoLP/DoLP to be meaningful: S0 above `DARK * top`,
        `top` defaulting to the 99.5th percentile of the four channels -- pass a
        precomputed value to reuse one already available elsewhere (e.g. a display
        brightness scale shared with other pictures of the same frame).
        """
        if top is None:
            top = max(float(np.percentile(c, 99.5)) for c in self.channels)
        return self.s0 > DARK * top

    def color_image(self, dolp_brightness=False, dolp_top=None, lit_top=None):
        """AoLP as a hue (HSV) picture, black where there is too little light (see
        :meth:`lit_mask`).

        By default (`dolp_brightness=False`) the brightness (HSV "value") is a flat
        on/off mask from total intensity (S0) alone: any lit pixel shows a fully-
        saturated color, even where DoLP is near zero -- under circular illumination
        (QWP) that is mostly noise, since the hue (atan2(S2,S1)) is essentially random
        when S1,S2 are both small. With `dolp_brightness=True`, the value channel is
        DoLP itself instead (stretched to `dolp_top`, its 99.5th percentile by
        default): only pixels with a real, resolvable polarization signal show color,
        scaled by how strong that signal is.
        """
        from PIL import Image as PILImage

        lit = self.lit_mask(lit_top)
        aolp_deg, dolp = self.aolp, self.dolp
        hue = (((aolp_deg / 180.0) + 0.5) * 255).astype(np.uint8)
        if dolp_brightness:
            if dolp_top is None:
                dolp_top = max(float(np.percentile(dolp, 99.5)), 1e-6)
            value = (lit * np.clip(dolp / dolp_top, 0, 1) * 255).astype(np.uint8)
        else:
            value = (lit * 255).astype(np.uint8)
        return PILImage.fromarray(np.dstack([hue, np.full_like(hue, 255), value]), "HSV").convert("RGB")

    def dolp_image(self):
        """DoLP as an 8-bit grayscale picture (white = 1)."""
        from PIL import Image as PILImage

        return PILImage.fromarray((np.clip(self.dolp, 0, 1) * 255).astype(np.uint8))

    def save(self, chosen_path, note="One frame"):
        """Write this frame as I0/I45/I90/I135/AoLP/DoLP 16-bit TIFFs plus a colorized
        AoLP_color.tiff and a readme.txt, in a new folder named after `chosen_path`
        (any extension dropped). Returns the folder path. `note` is a short caller-
        supplied description of provenance (e.g. "Average of 100 raw mosaics"),
        written at the top of readme.txt.

        Encoding of the 16-bit files (documented again in readme.txt inside the folder):
          I0/I45/I90/I135.tiff : raw ADU (0..4095) stretched to the full 16-bit range (x 65535/4095)
          AoLP.tiff             : degrees in [-90, 90) mapped to [0, 65535]
          DoLP.tiff              : [0, 1] mapped to [0, 65535]
          AoLP_color.tiff        : the same hue picture as color_image(dolp_brightness=True)
                                   (8-bit RGB) -- not raw data, for a quick look / figures
        """
        import os

        from PIL import Image as PILImage

        i0, i45, i90, i135 = self.channels            # float32, so this also works on an average()
        aolp_deg, dolp = self.aolp, self.dolp

        folder = os.path.splitext(chosen_path)[0]
        os.makedirs(folder, exist_ok=True)

        for name, channel in zip(CHANNEL_NAMES, (i0, i45, i90, i135)):
            scaled = np.rint(channel * (FULL_16_BIT / FULL_12_BIT)).astype(np.uint16)
            PILImage.fromarray(scaled).save(os.path.join(folder, f"{name}.tiff"))

        aolp_16 = np.rint((aolp_deg + 90.0) * (FULL_16_BIT / 180.0)).clip(0, FULL_16_BIT).astype(np.uint16)
        PILImage.fromarray(aolp_16).save(os.path.join(folder, "AoLP.tiff"))

        dolp_16 = np.rint(np.clip(dolp, 0, 1) * FULL_16_BIT).astype(np.uint16)
        PILImage.fromarray(dolp_16).save(os.path.join(folder, "DoLP.tiff"))

        self.color_image(dolp_brightness=True).save(os.path.join(folder, "AoLP_color.tiff"))

        with open(os.path.join(folder, "readme.txt"), "w") as f:
            f.write(f"{note}, computed in float32, rounded to 16-bit on save.\n\n"
                    f"I0/I45/I90/I135.tiff : raw ADU (0..4095) stretched to the full 16-bit range (x {FULL_16_BIT/FULL_12_BIT:.6f})\n"
                    f"AoLP.tiff             : degrees in [-90, 90) mapped to [0, 65535]  "
                    f"-> degrees = pixel/65535*180 - 90\n"
                    f"DoLP.tiff             : [0, 1] mapped to [0, 65535]  -> dolp = pixel/65535\n"
                    f"AoLP_color.tiff        : 8-bit RGB, hue = AoLP, brightness = DoLP -- "
                    f"a picture, not raw data\n")

        return folder
