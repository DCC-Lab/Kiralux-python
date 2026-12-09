"""Align the sections of a series with rigid transforms and stack them into a volume.

Works on what retardance_series.py wrote (<series>/analysis). Each section is rotated
and translated -- nothing else -- onto its neighbours, starting from an anchor section
and walking outwards in both directions.

    python examples/register_series.py ~/Desktop/Kiralux-series-2026-12-08

What is matched is the retardance map, blurred and clipped: unstained tissue is almost
transparent, so the intensity shows mostly dust, bubbles and the edge of the section,
while the birefringent tracts are bright and change slowly from one section to the next.

Before matching, the regions where the retardance is high but its axis is random from
one pixel to the next are masked out (see incoherent()): these are not birefringence
but fine intensity texture, which the 2 x 2 analysers of a super-pixel read as
polarization. On these slides they are mostly pieces of other, denser tissue.

A section is matched against the mean of the last few sections already aligned, so it
lands directly in the common frame (no chain of transforms to compound). For each
candidate rotation the best translation is found by cross-correlation; the score is the
normalized correlation of the overlap, 1 = identical. A section scoring under --accept
is aligned as well as it can be, but marked rejected: it is left out of the template
the next sections are matched against, and of nothing else.

Written to <series>/registration (or --out):

    transforms.csv        sample, angle (deg), dx, dy (pixels of the analysis maps), score, accepted
    retardance.npy        the aligned volume, (section, y, x), float32 degrees, binned by --bin
    axis.npy              the same for the axis, degrees in [0, 90), turned with the section
    intensity.npy         the same for S0, as a fraction of its field median
    masked.npy            True where incoherent() masked the section (bool, same shape)
    aligned_retardance.png, aligned_axis.png   every aligned section, side by side
    reslices.png          the volume cut along the two other planes
    before_after.gif      the series flipped through, as acquired and aligned

Pixels that a transform brings in from outside the field are NaN in the volumes. The
masked regions are left in retardance.npy and axis.npy -- apply masked.npy to remove
them -- but are blanked in the pictures.
"""
import argparse
import csv
import glob
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image as PILImage
from scipy import ndimage

from retardance_reference import axis_picture
from retardance_series import overview

MATCH_BIN = 8                                     # the matching is done on maps binned this much
MATCH_TOP = 8.0                                   # retardance above this (deg) counts no more than this
COHERENCE_SIGMA = 4.0                             # pixels over which the axis must agree
AXIS_SENSE = +1                                   # +1: the axis angle grows the way ndimage.rotate's angle does


def binned(image, factor):
    height, width = (image.shape[0] // factor) * factor, (image.shape[1] // factor) * factor
    return image[:height, :width].reshape(height // factor, factor, width // factor, factor).mean(axis=(1, 3))


def move(image, angle, dy, dx, order=1, fill=np.nan):
    """`image` turned by `angle` degrees about its centre, then shifted by (dy, dx) pixels."""
    turned = ndimage.rotate(image, angle, reshape=False, order=order, mode="constant", cval=fill)
    return ndimage.shift(turned, (dy, dx), order=order, mode="constant", cval=fill)


def best_shift(fixed, moving, limit):
    """(score, dy, dx): the shift of `moving`, within `limit` pixels, that matches `fixed` best."""
    height, width = fixed.shape
    shape = (2 * height, 2 * width)
    a, b = fixed - fixed.mean(), moving - moving.mean()
    correlation = np.fft.irfft2(np.fft.rfft2(a, shape) * np.conj(np.fft.rfft2(b, shape)), shape)
    correlation = np.fft.fftshift(correlation)[height - limit:height + limit + 1, width - limit:width + limit + 1]
    y, x = np.unravel_index(np.argmax(correlation), correlation.shape)
    return float(correlation[y, x] / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12)), y - limit, x - limit


def register(fixed, moving, angles, limit):
    """(score, angle, dy, dx) of the rigid transform of `moving` onto `fixed`."""
    best = (-1.0, 0.0, 0, 0)
    for angle in angles:
        score, dy, dx = best_shift(fixed, move(moving, angle, 0, 0, fill=0.0), limit)
        best = max(best, (score, float(angle), int(dy), int(dx)))
    return best


def incoherent(delta, axis, level=2.0, coherence=0.45):
    """Mask of the regions with a retardance above `level` degrees whose axis is random.

    The coherence is |mean of delta exp(4i axis)| / mean of delta over a neighbourhood:
    1 where every pixel has the same axis, near 0 where they point anywhere."""
    angle = np.radians(4 * axis)                   # period 90 deg -> a full turn
    mean = ndimage.gaussian_filter(delta, COHERENCE_SIGMA)
    vector = np.hypot(ndimage.gaussian_filter(delta * np.cos(angle), COHERENCE_SIGMA),
                      ndimage.gaussian_filter(delta * np.sin(angle), COHERENCE_SIGMA))
    mask = (mean > level) & (vector < coherence * mean)
    return ndimage.binary_dilation(ndimage.binary_opening(mask, iterations=3), iterations=12)


def feature(delta, mask):
    """What is matched: the retardance outside the mask, clipped, binned and blurred."""
    return ndimage.gaussian_filter(binned(np.where(mask, 0.0, np.minimum(delta, MATCH_TOP)), MATCH_BIN), 1.5)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("series", help="folder written by acquire_series.py, already through retardance_series.py")
    ap.add_argument("--out", help="where to write (default: <series>/registration)")
    ap.add_argument("--anchor", type=int, help="number of the section the others are aligned to (default: the middle one)")
    ap.add_argument("--window", type=int, default=3, help="aligned sections averaged into the template")
    ap.add_argument("--max-angle", type=float, default=30.0, help="largest rotation tried, degrees")
    ap.add_argument("--max-shift", type=float, default=0.35, help="largest shift tried, as a fraction of the field")
    ap.add_argument("--accept", type=float, default=0.5, help="score under which a section is marked rejected")
    ap.add_argument("--bin", type=int, default=2, help="binning of the volumes written")
    ap.add_argument("--top", type=float, default=10.0, help="retardance at the top of the colour scale, degrees")
    args = ap.parse_args()

    series = os.path.expanduser(args.series)
    analysis = f"{series}/analysis"
    out = os.path.expanduser(args.out) if args.out else f"{series}/registration"
    os.makedirs(out, exist_ok=True)
    names = sorted(os.path.basename(p)[:-len("_retardance_deg.npy")] for p in glob.glob(f"{analysis}/sample-*_retardance_deg.npy"))
    if len(names) < 2:
        raise SystemExit(f"{analysis}: run retardance_series.py first")
    masks, features = [], []
    for name in names:
        delta = np.load(f"{analysis}/{name}_retardance_deg.npy")
        masks.append(incoherent(delta, np.load(f"{analysis}/{name}_axis_deg.npy")))
        features.append(feature(delta, masks[-1]))
    print(f"masked as incoherent: {100 * np.mean(masks):.1f} % of the pixels of the series")
    limit = int(args.max_shift * max(features[0].shape))
    coarse = np.arange(-args.max_angle, args.max_angle + 0.1, 2.0)

    numbers = [int(name.split("-")[-1]) for name in names]
    anchor = numbers.index(args.anchor) if args.anchor else len(names) // 2
    transforms = {anchor: (1.0, 0.0, 0, 0)}
    print(f"{len(names)} sections, anchor {names[anchor]}")
    for step in (+1, -1):
        recent = [features[anchor]]                # aligned features, the newest last
        for index in range(anchor + step, len(names) if step > 0 else -1, step):
            template = np.mean(recent[-args.window:], axis=0)
            _, angle, _, _ = register(template, features[index], coarse, limit)
            score, angle, dy, dx = register(template, features[index], angle + np.arange(-1.5, 1.6, 0.25), limit)
            transforms[index] = (score, angle, dy, dx)
            if score >= args.accept:
                recent.append(move(features[index], angle, dy, dx, fill=0.0))
            print(f"{names[index]}  angle {angle:+6.2f} deg  shift ({dx * MATCH_BIN:+5d}, {dy * MATCH_BIN:+5d}) px  "
                  f"score {score:.2f}{'' if score >= args.accept else '  REJECTED'}", flush=True)

    with open(f"{out}/transforms.csv", "w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("sample", "angle_deg", "dx_px", "dy_px", "score", "accepted"))
        for index, name in enumerate(names):
            score, angle, dy, dx = transforms[index]
            writer.writerow((name, f"{angle:.2f}", dx * MATCH_BIN, dy * MATCH_BIN, f"{score:.3f}", int(score >= args.accept)))

    volumes = {"retardance": [], "axis": [], "intensity": [], "masked": []}
    before = []
    for index, name in enumerate(names):
        score, angle, dy, dx = transforms[index]
        dy, dx = dy * MATCH_BIN / args.bin, dx * MATCH_BIN / args.bin
        delta = binned(np.load(f"{analysis}/{name}_retardance_deg.npy"), args.bin)
        axis = np.radians(4 * np.load(f"{analysis}/{name}_axis_deg.npy"))     # period 90 deg -> a full turn
        cosine, sine = (move(binned(f(axis), args.bin), angle, dy, dx) for f in (np.cos, np.sin))
        before.append(binned(delta, 2))
        volumes["masked"].append(move(binned(masks[index].astype(np.float32), args.bin), angle, dy, dx, fill=0.0) > 0.5)
        volumes["retardance"].append(move(delta, angle, dy, dx))
        volumes["axis"].append(np.mod(np.degrees(np.arctan2(sine, cosine)) / 4 + AXIS_SENSE * angle, 90.0))
        intensity = f"{series}/{name}/I0.tiff"
        if os.path.exists(intensity):
            s0 = sum(np.asarray(PILImage.open(f"{series}/{name}/{c}.tiff"), dtype=np.float32) for c in ("I0", "I45", "I90", "I135"))
            volumes["intensity"].append(move(binned(s0 / np.median(s0), args.bin), angle, dy, dx))
    for name, sections in volumes.items():
        if sections:
            volumes[name] = np.stack(sections).astype(bool if name == "masked" else np.float32)
            np.save(f"{out}/{name}.npy", volumes[name])
    delta = np.where(volumes["masked"], 0.0, np.nan_to_num(volumes["retardance"]))
    axis = np.nan_to_num(volumes["axis"])

    thumbnail = max(1, 6 // args.bin)
    overview(f"{out}/aligned_retardance.png", names, delta[:, ::thumbnail, ::thumbnail], 13, cmap="inferno", vmin=0, vmax=args.top)
    overview(f"{out}/aligned_axis.png", names, [axis_picture(d, a, args.top) for d, a in
                                              zip(delta[:, ::thumbnail, ::thumbnail], axis[:, ::thumbnail, ::thumbnail])], 13)

    depth, height, width = delta.shape
    fig, axs = plt.subplots(2, 2, figsize=(18, 12), facecolor="black")
    cuts = ((axs[0, 0], delta.max(axis=0), "Maximum along the series", "auto"),
            (axs[0, 1], delta.mean(axis=0), "Mean along the series", "auto"),
            (axs[1, 0], delta[:, height // 3, :], f"Cut at y = {height // 3}: section number against x", "auto"),
            (axs[1, 1], delta[:, :, width // 2].T, f"Cut at x = {width // 2}: y against section number", "auto"))
    for ax, picture, title, aspect in cuts:
        ax.imshow(picture, cmap="inferno", vmin=0, vmax=args.top, aspect=aspect, interpolation="nearest")
        ax.set_title(title, color="w")
        ax.axis("off")
    fig.tight_layout()
    fig.savefig(f"{out}/reslices.png", dpi=90, facecolor="black")
    plt.close(fig)

    colours = plt.get_cmap("inferno")
    frames = []
    for raw, aligned in zip(before, delta):
        pair = np.hstack([raw, np.zeros((raw.shape[0], 8)), binned(aligned, 2)]) / args.top
        frames.append(PILImage.fromarray((colours(np.clip(pair, 0, 1))[..., :3] * 255).astype(np.uint8)))
    frames[0].save(f"{out}/before_after.gif", save_all=True, append_images=frames[1:], duration=120, loop=0)

    rejected = [names[i] for i in range(len(names)) if transforms[i][0] < args.accept]
    print(f"rejected ({len(rejected)}): {', '.join(rejected) or 'none'}")
    print(f"wrote the volumes {delta.shape} and the pictures to {out}")


if __name__ == "__main__":
    main()
