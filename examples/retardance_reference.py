"""Retardance and axis of a sample under circular (polarizer + quarter-wave plate)
illumination, with a no-sample reference subtracted pixel by pixel.

Works on the folders written by preview_mytk_channels.py ("Save as...", or save() by
remote control): each holds I0/I45/I90/I135.tiff, the average of N frames. Give several
folders of the same scene to average them further (and to get a noise estimate).

    python examples/retardance_reference.py run/sample-1 run/sample-2 \\
        --ref run/reference-1 run/reference-2 --out run/sample

Model, as in retardance_qwp.py (ideal linear retarder on circular light):

    delta = arcsin(DoLP)                 retardance, 0..90 deg
    alpha = AoLP - 45 deg  (mod 90)      axis; fast and slow are not told apart

Three versions are computed and drawn one above the other:

    raw         straight from the measured S1/S0 and S2/S0
    background  the reference alone: what the set-up shows without a sample
    referenced  the reference's S1/S0 and S2/S0 subtracted from the sample's, per pixel

Why the reference matters: the illumination is not equally circular across the field
(measured here: 1.6 deg of apparent retardance at the median, 8 deg in the corners), and the four
analysers of each super-pixel do not transmit identically. Both add a linear
polarization that has nothing to do with the sample, as large as the signal of a thin
tissue section, fixed in the camera frame, and identical in every frame -- so averaging
more frames does not remove it, and a single constant (see "corrected" below) does not
either. Subtracting in Stokes space, not the retardances, is what cancels it: the
background adds as a vector to the sample's (S1, S2), to first order in the retardance.
That is accurate for a few degrees; treat tens of degrees with caution.

Take the reference with the sample out of the beam and nothing else touched (polarizer,
plate, lamp, focus). The exposure may change: only S1/S0 and S2/S0 are used. A clear
area of the same slide is a better reference than no slide at all, since it also
removes what the glass and the mounting medium add.

Without --ref, "corrected" replaces "referenced": the field median of S1/S0 and S2/S0
is subtracted instead. It is a poor substitute (the background is a gradient).

Delta is slightly under-estimated: the light is taken as perfectly circular (p = 1).

Writes <out>.png, and <out>_retardance_<version>_deg.npy / <out>_axis_<version>_deg.npy
for each version (float32, half the sensor's resolution).
"""
import argparse

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import hsv_to_rgb
from PIL import Image as PILImage

from kiralux.frame import FULL_12_BIT, FULL_16_BIT

NAMES = ("I0", "I45", "I90", "I135")
BLACK = 21.0                                      # ADU of a pixel without light (measured on the CS505MUP1)


def normalized_stokes(folders):
    """(S0, S1/S0, S2/S0) of the average of these saved folders, in ADU above black."""
    i0, i45, i90, i135 = (
        np.mean([np.asarray(PILImage.open(f"{folder}/{name}.tiff"), dtype=np.float32) for folder in folders], axis=0)
        * (FULL_12_BIT / FULL_16_BIT) - BLACK for name in NAMES)
    s0 = np.maximum((i0 + i45 + i90 + i135) / 2, 1e-6)
    return s0, (i0 - i90) / s0, (i45 - i135) / s0


def invert(q, u):
    """Retardance (deg) and axis (deg, mod 90) from S1/S0 and S2/S0."""
    delta = np.degrees(np.arcsin(np.clip(np.hypot(q, u), 0, 1)))
    axis = np.mod(np.degrees(0.5 * np.arctan2(u, q)) - 45.0, 90.0)
    return delta, axis


def describe(name, delta):
    low, median, high, top = np.percentile(delta, [5, 50, 95, 99])
    print(f"{name:10s}: retardance median {median:.2f} deg  (5%: {low:.2f}, 95%: {high:.2f}, 99%: {top:.2f})")


def axis_picture(delta, axis, top):
    """The axis as a hue (0 to 90 deg around the colour wheel), as bright as the retardance."""
    return hsv_to_rgb(np.dstack([axis / 90.0, np.ones_like(axis), np.clip(delta / top, 0, 1)]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sample", nargs="+", help="folder(s) saved by preview_mytk_channels.py, with the sample")
    ap.add_argument("--ref", nargs="+", help="folder(s) saved the same way, without the sample")
    ap.add_argument("--out", default="retardance_reference", help="prefix of the files written")
    args = ap.parse_args()

    s0, q, u = normalized_stokes(args.sample)
    print(f"sample: {len(args.sample)} folder(s); S0 median {np.median(s0):.0f} ADU")
    if len(args.sample) > 1:                      # two halves of the same scene differ by the noise only
        half = len(args.sample) // 2
        (_, qa, _), (_, qb, _) = normalized_stokes(args.sample[:half]), normalized_stokes(args.sample[half:])
        noise = float(np.std(qa - qb)) / 2
        print(f"per-pixel noise on S1/S0 of the average: {noise:.5f}  (= {np.degrees(noise):.3f} deg of retardance)")

    results = {"raw": invert(q, u)}
    if args.ref:
        _, q_ref, u_ref = normalized_stokes(args.ref)
        print(f"reference: {len(args.ref)} folder(s)")
        results["background"] = invert(q_ref, u_ref)
        results["referenced"] = invert(q - q_ref, u - u_ref)
    else:
        q0, u0 = float(np.median(q)), float(np.median(u))
        print(f"no reference: subtracting the field median, S1/S0 {q0:+.4f}  S2/S0 {u0:+.4f}")
        results["corrected"] = invert(q - q0, u - u0)
    for name, (delta, axis) in results.items():
        describe(name, delta)
        np.save(f"{args.out}_retardance_{name}_deg.npy", delta.astype(np.float32))
        np.save(f"{args.out}_axis_{name}_deg.npy", axis.astype(np.float32))

    rows = max(len(results), 2)
    fig, axs = plt.subplots(rows, 3, figsize=(21, 6 * rows), facecolor="black", squeeze=False)
    top = float(np.percentile(list(results.values())[-1][0], 99.5))      # one scale, set by the final version
    axs[0, 0].imshow(s0, cmap="gray")
    axs[0, 0].set_title("Intensity S0", color="w")
    histogram = axs[1, 0]
    histogram.set_facecolor("black")
    for row, (name, (delta, axis)) in enumerate(results.items()):
        image = axs[row, 1].imshow(delta, cmap="inferno", vmin=0, vmax=top)
        axs[row, 1].set_title(f"Retardance, {name} (deg) - median {np.median(delta):.2f}", color="w")
        fig.colorbar(image, ax=axs[row, 1], fraction=0.04, pad=0.02).ax.tick_params(colors="w")
        axs[row, 2].imshow(axis_picture(delta, axis, top))
        axs[row, 2].set_title(f"Axis, {name} (hue: 0 to 90 deg, brightness: retardance)", color="w")
        histogram.hist(delta.ravel(), bins=200, range=(0, top), histtype="step", label=name)
    histogram.set_xlabel("retardance (deg)", color="w")
    histogram.set_title("Retardance histogram", color="w")
    histogram.tick_params(colors="w")
    histogram.legend()
    for ax in axs.ravel():
        if ax is not histogram:
            ax.axis("off")
    fig.tight_layout()
    fig.savefig(f"{args.out}.png", dpi=110, facecolor="black")
    print(f"wrote {args.out}.png and the {args.out}_*.npy maps")


if __name__ == "__main__":
    main()
