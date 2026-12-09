"""Retardance and axis of every sample of a series, with one no-sample reference.

Works on the folder written by acquire_series.py: sample-001, sample-002, ... and at
least one reference-NNN. The method is the one of retardance_reference.py (the
reference's S1/S0 and S2/S0 are subtracted from the sample's, pixel by pixel, then
delta = arcsin(DoLP) and axis = AoLP - 45 deg mod 90); read its docstring for the model
and its limits.

    python examples/retardance_series.py ~/Desktop/Kiralux-series-2026-12-08

Several references are averaged. Written to <series>/analysis (or --out):

    <sample>_retardance_deg.npy   float32, degrees, half the sensor's resolution
    <sample>_axis_deg.npy         float32, degrees in [0, 90)
    <sample>.png                  intensity, retardance, axis; same scale for every sample
    summary.csv                   one line per sample
    overview_retardance.png       every retardance map, side by side
    overview_axis.png             every axis map, side by side

Columns of summary.csv. Retardances are in degrees, over the whole field:

    s0_median                 intensity, ADU above black
    raw_median                retardance before the reference is subtracted
    median, mean, p95, p99    retardance, referenced
    fraction_above            fraction of the field above --threshold degrees
    axis_mean, axis_coherence circular mean of the axis (period 90 deg) weighted by the
                              retardance, and how aligned it is: 1 = one direction,
                              0 = every direction
"""
import argparse
import csv
import glob
import os
from concurrent.futures import ProcessPoolExecutor
from functools import partial

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from retardance_reference import axis_picture, invert, normalized_stokes

COLUMNS = ("sample", "s0_median", "raw_median", "median", "mean", "p95", "p99", "fraction_above",
           "axis_mean", "axis_coherence")
THUMBNAIL = 6                                     # the overviews keep one pixel in THUMBNAIL


def analyse(folder, reference, out, top, threshold):
    """Maps, picture and statistics of one sample folder. Returns (statistics, thumbnails)."""
    name = os.path.basename(folder)
    q_ref, u_ref = np.load(reference)
    s0, q, u = normalized_stokes([folder])
    raw, _ = invert(q, u)
    delta, axis = invert(q - q_ref, u - u_ref)
    np.save(f"{out}/{name}_retardance_deg.npy", delta.astype(np.float32))
    np.save(f"{out}/{name}_axis_deg.npy", axis.astype(np.float32))

    vector = np.sum(delta * np.exp(1j * np.radians(4 * axis)))             # period 90 deg -> full turn
    median, p95, p99 = np.percentile(delta[::2, ::2], [50, 95, 99])
    statistics = dict(sample=name, s0_median=f"{np.median(s0):.0f}", raw_median=f"{np.median(raw):.3f}",
                      median=f"{median:.3f}", mean=f"{delta.mean():.3f}", p95=f"{p95:.3f}", p99=f"{p99:.3f}",
                      fraction_above=f"{float(np.mean(delta > threshold)):.4f}",
                      axis_mean=f"{np.degrees(np.angle(vector)) / 4 % 90:.1f}",
                      axis_coherence=f"{abs(vector) / max(float(delta.sum()), 1e-9):.3f}")

    colours = axis_picture(delta, axis, top)
    fig, axs = plt.subplots(1, 3, figsize=(21, 6.2), facecolor="black")
    axs[0].imshow(s0, cmap="gray")
    axs[0].set_title(f"{name} - intensity S0", color="w")
    image = axs[1].imshow(delta, cmap="inferno", vmin=0, vmax=top)
    axs[1].set_title(f"Retardance (deg) - median {median:.2f}, 99%: {p99:.1f}", color="w")
    fig.colorbar(image, ax=axs[1], fraction=0.04, pad=0.02).ax.tick_params(colors="w")
    axs[2].imshow(colours)
    axs[2].set_title("Axis (hue: 0 to 90 deg, brightness: retardance)", color="w")
    for ax in axs:
        ax.axis("off")
    fig.tight_layout()
    fig.savefig(f"{out}/{name}.png", dpi=80, facecolor="black")
    plt.close(fig)
    return statistics, delta[::THUMBNAIL, ::THUMBNAIL].astype(np.float32), colours[::THUMBNAIL, ::THUMBNAIL]


def overview(path, names, pictures, columns, **imshow):
    rows = -(-len(names) // columns)
    fig, axs = plt.subplots(rows, columns, figsize=(2.4 * columns, 2.2 * rows), facecolor="black", squeeze=False)
    for ax in axs.ravel():
        ax.axis("off")
    for ax, name, picture in zip(axs.ravel(), names, pictures):
        ax.imshow(picture, **imshow)
        ax.set_title(name.replace("sample-", ""), color="w", fontsize=9, pad=2)
    fig.tight_layout(pad=0.3)
    fig.savefig(path, dpi=100, facecolor="black")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("series", help="folder written by acquire_series.py")
    ap.add_argument("--out", help="where to write (default: <series>/analysis)")
    ap.add_argument("--top", type=float, default=10.0, help="retardance at the top of the colour scale, degrees")
    ap.add_argument("--threshold", type=float, default=3.0, help="retardance counted as birefringent, degrees")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    series = os.path.expanduser(args.series)
    out = os.path.expanduser(args.out) if args.out else f"{series}/analysis"
    os.makedirs(out, exist_ok=True)
    references = sorted(glob.glob(f"{series}/reference-*"))
    samples = sorted(glob.glob(f"{series}/sample-*"))
    if not references or not samples:
        raise SystemExit(f"{series}: need at least one reference-* and one sample-* folder")
    print(f"{len(samples)} sample(s), reference: {', '.join(os.path.basename(r) for r in references)}")

    _, q_ref, u_ref = normalized_stokes(references)
    background, _ = invert(q_ref, u_ref)
    print(f"background alone: retardance median {np.median(background):.2f} deg, 99%: {np.percentile(background, 99):.2f}")
    reference = f"{out}/reference_stokes.npy"
    np.save(reference, np.stack([q_ref, u_ref]).astype(np.float32))

    work = partial(analyse, reference=reference, out=out, top=args.top, threshold=args.threshold)
    rows, retardances, colours = [], [], []
    with ProcessPoolExecutor(args.workers) as pool:
        for statistics, retardance, colour in pool.map(work, samples):
            rows.append(statistics)
            retardances.append(retardance)
            colours.append(colour)
            print("  ".join(f"{statistics[c]:>10s}" for c in COLUMNS[:7]), flush=True)

    with open(f"{out}/summary.csv", "w", newline="") as file:
        writer = csv.DictWriter(file, COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    names = [row["sample"] for row in rows]
    overview(f"{out}/overview_retardance.png", names, retardances, 13, cmap="inferno", vmin=0, vmax=args.top)
    overview(f"{out}/overview_axis.png", names, colours, 13)
    print(f"wrote {len(rows)} samples to {out}")


if __name__ == "__main__":
    main()
