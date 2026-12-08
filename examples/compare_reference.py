"""Side by side, for one or several runs: retardance and axis without and with the
no-sample reference, all on one scale.

Reads the maps written by retardance_reference.py (run with --ref); give the same
prefixes that were given to its --out:

    python examples/compare_reference.py run/sample run/sample2 --out run/comparison

One row per run: retardance raw, retardance referenced, axis raw, axis referenced.
What goes dark between the two is what the set-up added; what stays is the sample.
"""
import argparse
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from retardance_reference import axis_picture

VERSIONS = (("raw", "without reference"), ("referenced", "with reference"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("prefix", nargs="+", help="--out prefix of a retardance_reference.py run made with --ref")
    ap.add_argument("--top", type=float, default=10.0, help="top of the retardance scale, in degrees")
    ap.add_argument("--out", default="comparison_reference", help="name of the picture, without .png")
    args = ap.parse_args()

    fig, axs = plt.subplots(len(args.prefix), 4, figsize=(26, 5.75 * len(args.prefix)), facecolor="black", squeeze=False)
    for row, prefix in enumerate(args.prefix):
        title = os.path.basename(prefix)
        for column, (version, label) in enumerate(VERSIONS):
            delta = np.load(f"{prefix}_retardance_{version}_deg.npy")
            axis = np.load(f"{prefix}_axis_{version}_deg.npy")
            image = axs[row, column].imshow(delta, cmap="inferno", vmin=0, vmax=args.top)
            axs[row, column].set_title(f"{title}: retardance, {label}\nmedian {np.median(delta):.2f} deg", color="w", fontsize=14)
            axs[row, 2 + column].imshow(axis_picture(delta, axis, args.top))
            axs[row, 2 + column].set_title(f"{title}: axis, {label}\nhue 0 to 90 deg, brightness = retardance", color="w", fontsize=14)
        colorbar = fig.colorbar(image, ax=axs[row, :2], fraction=0.02, pad=0.01)
        colorbar.ax.tick_params(colors="w")
        colorbar.set_label("retardance (deg)", color="w")
    for ax in axs.ravel():
        ax.axis("off")
    fig.savefig(f"{args.out}.png", dpi=100, facecolor="black", bbox_inches="tight")
    print(f"wrote {args.out}.png")


if __name__ == "__main__":
    main()
