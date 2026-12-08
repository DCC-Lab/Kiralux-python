"""Acquire a series of samples through the running preview_mytk_channels.py, one key press
each: change the slide, focus with the Focus box, press Enter.

    python examples/preview_mytk_channels.py          # in one terminal: the live preview
    python examples/acquire_series.py --out ~/data/series1 --frames 50

At the prompt:
    Enter        acquire the next sample: folder <out>/sample-001, -002, ...
    a name       acquire into <out>/<name> instead
    r            acquire a reference (no sample in the beam): <out>/reference-001, ...
    a            run the auto exposure now
    q            quit

Made to be quick, for long series:
  - the exposure is set once (auto exposure, on the first acquisition) and then kept. It is
    only searched again when a frame shows saturated pixels, which a look at one frame tells.
    Every slide shares the same brightest spot, the bare glass, so that is rare.
  - each acquisition is one average of --frames frames. The noise per pixel on the
    retardance goes as 1/sqrt(frames); measured: 0.05 deg for 100 frames, 0.07 deg for 50,
    0.10 deg for 25 -- already below what the reference subtraction leaves (a few tenths).
  - the time left is the camera's frame rate. On a USB 2 link (480 Mb/s) the 7.5 MB frames
    arrive at 5 to 6 per second, whatever the exposure; on USB 3 the camera sends about 30.
    The link speed is printed by:  ioreg -p IOUSB -l | grep -i -E "product name|linkspeed"

Analyse afterwards with retardance_reference.py, e.g.
    python examples/retardance_reference.py series1/sample-001 --ref series1/reference-001 --out series1/sample-001
"""
import argparse
import os
import time

import mytk

APP_NAME = "Kiralux live preview: channels"


def wait_until(app, key, timeout=120.0):
    """Wait for status()[key] to turn False; the status at that moment."""
    deadline = time.time() + timeout
    while True:
        status = app.status()
        if not status[key]:
            return status
        if time.time() > deadline:
            raise TimeoutError(f"the app is still busy ({key}) after {timeout:.0f} s: {status['message']}")
        time.sleep(0.1)


def auto_exposure(app):
    app.auto_exposure()
    print("  " + wait_until(app, "auto_exposure")["message"])
    time.sleep(0.5)                               # let a frame at the final exposure arrive


def acquire(app, folder, frames):
    """Save one average of `frames` frames into `folder`; the seconds it took."""
    if app.statistics()["all"]["saturated_fraction"] > 0:
        print("  saturated pixels: searching the exposure again")
        auto_exposure(app)
    start = time.time()
    app.save(folder, frames)
    message = wait_until(app, "saving")["message"]
    if not message.startswith("saved"):
        raise RuntimeError(message)
    return time.time() - start


def next_free(out, kind):
    number = 1
    while os.path.exists(os.path.join(out, f"{kind}-{number:03d}")):
        number += 1
    return f"{kind}-{number:03d}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="folder of the series (created if needed)")
    ap.add_argument("--frames", type=int, default=50, help="frames averaged per acquisition (1 to 100)")
    ap.add_argument("--port", type=int, default=8777, help="remote-control port of the preview app")
    args = ap.parse_args()

    out = os.path.abspath(os.path.expanduser(args.out))
    os.makedirs(out, exist_ok=True)
    app = mytk.connect(port=args.port, app_name=APP_NAME)
    exposure_is_set = False
    print(f"series in {out}, {args.frames} frames per acquisition")
    while True:
        try:
            answer = input(f"[Enter: {next_free(out, 'sample')} | name | r: reference | a: auto exposure | q: quit] ").strip()
        except EOFError:
            break
        if answer == "q":
            break
        if answer == "a":
            auto_exposure(app)
            exposure_is_set = True
            continue
        name = next_free(out, "reference") if answer == "r" else answer or next_free(out, "sample")
        folder = os.path.join(out, name)
        if os.path.exists(folder):
            print(f"  {name} exists already: nothing done")
            continue
        if not exposure_is_set:
            auto_exposure(app)
            exposure_is_set = True
        seconds = acquire(app, folder, args.frames)
        levels, status = app.statistics()["all"], app.status()
        print(f"  {name}: {seconds:.1f} s at {status['exposure_us'] / 1000:.3g} ms, brightest pixel "
              f"{100 * levels['max'] / 4094:.0f}%, focus {app.focus()['value']:.2f}")


if __name__ == "__main__":
    main()
