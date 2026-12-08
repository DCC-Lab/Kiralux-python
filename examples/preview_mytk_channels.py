"""Live preview of the four analyser channels (I0, I45, I90, I135) with myTk, and of the
angle (AoLP) and degree (DoLP) of linear polarization computed from them.

The channels stay uint16 until the last step: they are strided views of the mosaic (no
copy, no float), scaled to 8 bits (brightest 0.5% saturate) only to be drawn. AoLP and
DoLP are computed on the same reduced images, in float32, via PolarFrame.from_channels()
-- all the polarimetric computation (and the TIFF saving) lives on PolarFrame itself
(kiralux/frame.py), independent of this app, so it can be reused (a script, a notebook)
without importing myTk.

    python examples/preview_mytk_channels.py --exp 10000

The running app can be driven from another process, without closing it (myTk remote
calls, XML-RPC on localhost:8777 unless --port says otherwise; --port -1 turns it off):

    mytk --list                               # the commands, with their arguments
    mytk "status()"
    mytk "set_exposure_us(230)"
    mytk "statistics()"                       # levels and saturation of the latest full-size frame
    mytk "save('/tmp/sample', 20)"            # like "Save as...", without the dialog
    mytk "focus()"                            # the focus score shown in the window, and its best

"Auto exposure" (or: mytk "auto_exposure()") sets the gain to 0 dB and looks for the longest
exposure without a saturated pixel: the brightest pixel ends up near 93% of full scale, which
is the best signal-to-noise ratio one frame can have. It climbs from a very short exposure,
because a grossly over-exposed sensor reads dark and would fool a search started from there.

The "Focus" box shows a sharpness score in real time (PolarFrame.sharpness: RMS gradient of
the intensity, in % of its mean), the best value seen and a trace of the last frames: move the
object until the score is back at its best. "Reset" forgets the best and the trace.

or, from Python:  import mytk; app = mytk.connect(); app.set_exposure_us(230)

Start/Stop pauses the camera, the slider sets the exposure time (logarithmic, in ms), and
"Save as..." waits for N fresh frames, averages the last N full-size raw mosaics (a deque
that never holds more than N) -- entirely in float32 -- then decodes the average into the
four analyser channels plus AoLP and DoLP, and writes all six as 16-bit TIFFs (rounded only
at this last step) in a new folder named after the chosen path (its extension, if any, is
dropped; the folder is created next to it). Close the window to stop.
Needs myTk:  pip install mytk
"""
import argparse
import threading
import time
from collections import deque
from tkinter import filedialog

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw
from mytk import App, Box, Button, Checkbox, Image, IntEntry, Label, RemoteControllable, Slider, remote_command

from kiralux import KiraluxCameraDevice, KiraluxDebug, PolarFrame

NAMES = ("I0", "I45", "I90", "I135", "AoLP (hue: -90 to +90 deg)", "DoLP (white: 1)")
LAYOUT = ((0, 0), (0, 1), (1, 0), (1, 1), (0, 2), (1, 2))        # (row, column) of each picture
STEP = 3                                          # show every 3rd pixel: still a view, still no copy
LOG_MS = (-1, 3)                                  # exposure slider: 0.1 ms to 1000 ms, on a log scale
MAX_IMAGES = 100                                  # a raw mosaic is 10 MB: they all wait in memory until averaged
FILE_TYPES = (("Folder name", "*.tiff"),)
FOCUS_TRACE = (160, 70)                           # size of the focus trace, one pixel per frame across
AUTO_RANGE_US = (40, 1_000_000)                   # where the auto exposure may go; it starts at the bottom
AUTO_TARGET = 0.93                                # brightest pixel, as a fraction of saturation (3 sigma of shot noise below it)
AUTO_STEPS = 16                                   # give up after that many changes
BLACK = 21                                        # what a pixel reads without light (measured)
SATURATED = 4094                                  # what a saturated pixel reads (measured: never 4095)


def stats_text(name, values, lit=None, circular=False):
    v = values[lit] if lit is not None else values.ravel()
    if v.size == 0:
        return f"{name}: no lit pixels"
    if circular:
        mean, std = PolarFrame.circular_mean_std_deg(v)
        return f"mean {mean:+.3f}°  std {std:.3f}°"
    return f"mean {v.mean():.3f}  std {v.std():.3f}"


class ChannelsApp(App, RemoteControllable):
    """The camera is only ever touched by the grab thread; the window just sets what it wants."""

    def __init__(self, camera, exposure_us):
        App.__init__(self, name="Kiralux live preview: channels", auto_position="top-left")
        self.camera = camera
        self.running = True
        self.pending = False                      # a frame is on its way to the window
        self.wanted = True                        # Start/Stop
        self.exposure_us = exposure_us            # what the slider asks for; the grab thread applies it
        self.recent = deque(maxlen=1)             # always the last N raw mosaics, N being the number of images to save
        self.save = None                          # {"path", "remaining"} while waiting for N fresh frames
        self.auto = None                          # {"skip", "steps", "gain"} while the auto exposure is searching
        self.following_slider = True              # False while the program, not the user, moves the slider
        self.latest = None                        # (frame number, exposure in us, raw mosaic) of the last frame
        self.frame_number = 0
        self.frames_per_second = 0.0
        self.focus_value = 0.0                    # PolarFrame.sharpness of the last frame
        self.focus_best = 0.0
        self.focus_history = deque(maxlen=FOCUS_TRACE[0])
        self.focus_text = "--"
        self.focus_best_text = "best --"
        self.message = ""

        # what the controls show and hold, bound to them (changing one changes the other)
        self.log_exposure = np.log10(exposure_us / 1000)
        self.exposure_text = f"{exposure_us / 1000:.3g} ms"
        self.button_text = "Stop"
        self.images_to_save = 1
        self.status_text = ""
        self.dolp_brightness = False              # AoLP hue brightness: flat S0 mask, or scaled by DoLP

        controls = Box(label="Camera")                  # a column on the left, the pictures on its right
        controls.grid_into(self.window, row=0, column=0, rowspan=4, padx=10, pady=10, sticky="n")
        self.start_button = Button(self.button_text, user_event_callback=self.toggle)
        self.start_button.grid_into(controls, row=0, column=0, padx=10, pady=(10, 5))
        Label("Exposure").grid_into(controls, row=1, column=0, padx=10, pady=(15, 0))
        exposure_label = Label(self.exposure_text)
        exposure_label.grid_into(controls, row=2, column=0, padx=10)
        self.slider = Slider(value=self.log_exposure, minimum=LOG_MS[0], maximum=LOG_MS[1], width=160)
        self.slider.grid_into(controls, row=3, column=0, padx=10, pady=5)
        Button("Auto exposure", user_event_callback=self.auto_exposure_clicked).grid_into(controls, row=4, column=0, padx=10, pady=5)
        Label("Save").grid_into(controls, row=5, column=0, padx=10, pady=(15, 0))
        count = IntEntry(value=self.images_to_save, minimum=1, maximum=MAX_IMAGES, width=6)
        count.grid_into(controls, row=6, column=0, padx=10)
        Label("images (averaged)").grid_into(controls, row=7, column=0, padx=10)
        Button("Save as...", user_event_callback=self.ask_where).grid_into(controls, row=8, column=0, padx=10, pady=(5, 10))
        dolp_checkbox = Checkbox(label="AoLP brightness = DoLP")
        dolp_checkbox.grid_into(controls, row=9, column=0, padx=10, pady=(5, 10))

        focus = Box(label="Focus")
        focus.grid_into(self.window, row=4, column=0, rowspan=3, padx=10, pady=10, sticky="n")
        focus_label = Label(self.focus_text, font=("Helvetica", 32, "bold"))
        focus_label.grid_into(focus, row=0, column=0, padx=10, pady=(5, 0))
        focus_best_label = Label(self.focus_best_text)
        focus_best_label.grid_into(focus, row=1, column=0, padx=10)
        self.focus_image = Image(pil_image=PILImage.new("L", FOCUS_TRACE))
        self.focus_image.grid_into(focus, row=2, column=0, padx=10, pady=5)
        Button("Reset", user_event_callback=self.reset_focus_clicked).grid_into(focus, row=3, column=0, padx=10, pady=(0, 10))

        blank = PILImage.new("L", (1224 // STEP, 1024 // STEP))
        self.images = []
        self.stat_labels = []
        for name, (row, column) in zip(NAMES, LAYOUT):
            base = 3 * row                            # title / image / stats, per panel row
            Label(name).grid_into(self.window, row=base, column=column + 1, pady=(10, 0))
            image = Image(pil_image=blank)
            image.grid_into(self.window, row=base + 1, column=column + 1, padx=5, pady=5)
            self.images.append(image)
            stat_label = Label("")                    # mean/std of that picture, updated every frame
            stat_label.grid_into(self.window, row=base + 2, column=column + 1, pady=(0, 5))
            self.stat_labels.append(stat_label)

        status = Label("")
        status.grid_into(self.window, row=6, column=0, columnspan=4, pady=(0, 10))

        self.bind_property_to_widget_value("log_exposure", self.slider)
        self.bind_property_to_widget_value("exposure_text", exposure_label)
        self.bind_property_to_widget_value("button_text", self.start_button)
        self.bind_property_to_widget_value("images_to_save", count)
        self.bind_property_to_widget_value("status_text", status)
        self.bind_property_to_widget_value("focus_text", focus_label)
        self.bind_property_to_widget_value("focus_best_text", focus_best_label)
        self.bind_property_to_widget_value("dolp_brightness", dolp_checkbox)
        self.add_observer(self, "log_exposure")

        self.grabber = threading.Thread(target=self.grab, daemon=True)
        self.grabber.start()

    # -- window side: ask, never touch the camera ----------------------------- #
    def toggle(self, event, button):
        self.wanted = not self.wanted
        self.button_text = "Stop" if self.wanted else "Start"

    def observed_property_changed(self, observed_object, observed_property_name, new_value, context):
        """The exposure slider moved (log10 of the exposure in ms), by the mouse or by the program."""
        if observed_property_name == "log_exposure" and self.following_slider:
            milliseconds = 10 ** new_value
            self.exposure_text = f"{milliseconds:.3g} ms"
            self.exposure_us = max(1, round(1000 * milliseconds))
            self.auto = None                      # the user took over
        super().observed_property_changed(observed_object, observed_property_name, new_value, context)

    def auto_exposure_clicked(self, event, button):
        self.auto_exposure()

    def reset_focus_clicked(self, event, button):
        self.reset_focus()

    def ask_where(self, event, button):
        path = filedialog.asksaveasfilename(parent=self.window.widget,
                                            title="Name the folder for the next images",
                                            defaultextension=".tiff", filetypes=FILE_TYPES)
        if path and self.save is None:
            self.wanted = True                    # the images come from the stream
            self.button_text = "Stop"
            self.save = {"path": path, "remaining": self.images_to_save}

    # -- remote side: the same requests, from another process (these run on the main thread) -- #
    @remote_command
    def status(self):
        """What the app is doing now. `frame_number` goes up with every frame captured."""
        return {"streaming": self.wanted, "exposure_us": self.exposure_us,
                "images_to_save": self.images_to_save, "dolp_brightness": bool(self.dolp_brightness),
                "saving": self.save is not None, "auto_exposure": self.auto is not None, "frame_number": self.frame_number,
                "frames_per_second": round(self.frames_per_second, 2), "message": self.message}

    @remote_command
    def start(self):
        """Same as the Start button."""
        self.wanted = True
        self.button_text = "Stop"
        return self.status()

    @remote_command(name="stop")
    def stop_streaming(self):
        """Same as the Stop button (the app stays open)."""
        self.wanted = False
        self.button_text = "Start"
        return self.status()

    @remote_command
    def get_exposure_us(self):
        return self.exposure_us

    @remote_command
    def set_exposure_us(self, microseconds):
        """Moves the slider too. The slider stops at 0.1 ms and 1000 ms; the camera takes values beyond."""
        self.auto = None
        return self.show_exposure(max(1, round(microseconds)))

    def show_exposure(self, microseconds):
        """Ask for exactly this exposure and make the slider and its label say so."""
        self.exposure_us = microseconds
        self.following_slider = False             # the slider follows; it must not round what was asked
        self.log_exposure = float(np.clip(np.log10(microseconds / 1000), *LOG_MS))
        self.following_slider = True
        self.exposure_text = f"{microseconds / 1000:.3g} ms"
        return self.exposure_us

    @remote_command
    def auto_exposure(self):
        """Same as the "Auto exposure" button: gain 0 dB, then the longest exposure without a
        saturated pixel. Returns at once; status()["auto_exposure"] turns False when it is done
        and "message" gives the result."""
        self.wanted = True
        self.button_text = "Stop"
        self.message = "auto exposure..."
        self.show_exposure(AUTO_RANGE_US[0])
        self.auto = {"skip": 1, "steps": AUTO_STEPS, "gain": True}
        return self.status()

    @remote_command
    def set_images_to_save(self, count):
        self.images_to_save = int(np.clip(count, 1, MAX_IMAGES))
        return self.images_to_save

    @remote_command
    def set_dolp_brightness(self, enabled):
        self.dolp_brightness = bool(enabled)
        return bool(self.dolp_brightness)

    @remote_command(name="save")
    def save_to(self, path, count=None):
        """Same as "Save as...", without the dialog: average the next `count` frames into a folder
        named after `path`. Returns at once; status()["saving"] turns False and "message" says where
        the files are when it is done."""
        if self.save is not None:
            raise RuntimeError("a save is already in progress")
        if count is not None:
            self.set_images_to_save(count)
        self.wanted = True
        self.button_text = "Stop"
        self.save = {"path": str(path), "remaining": self.images_to_save}
        return self.status()

    @remote_command
    def focus(self):
        """The focus score of the latest frame (higher is sharper) and the best since the last reset."""
        return {"value": self.focus_value, "best": self.focus_best, "frame_number": self.frame_number}

    @remote_command
    def reset_focus(self):
        """Forget the best focus score and the trace (do it after changing the scene)."""
        self.focus_best = 0.0
        self.focus_history.clear()
        return True

    @remote_command
    def statistics(self):
        """Raw levels (ADU, 0..4094) of the latest full-size frame: per analyser channel and overall,
        with the fraction of saturated pixels -- what one needs to choose an exposure."""
        if self.latest is None:
            raise RuntimeError("no frame yet")
        number, exposure_us, mosaic = self.latest
        def levels(values):
            median, p999 = np.percentile(values[::3, ::3], [50, 99.9])    # a ninth of the pixels is plenty (odd step: all four analysers)
            return {"min": int(values.min()), "median": float(median), "mean": float(values.mean()),
                    "p99.9": float(p999), "max": int(values.max()),
                    "saturated_fraction": float((values >= SATURATED).mean())}
        answer = {"frame_number": number, "exposure_us": exposure_us, "saturation_level": SATURATED,
                  "all": levels(mosaic)}
        for name, channel in zip(NAMES[:4], PolarFrame(mosaic).raw_channels):
            answer[name] = levels(channel)
        return answer

    # -- auto exposure: decided by the grab thread, one frame at a time -------- #
    def zero_gain(self):
        """Gain adds no signal, only noise and an earlier saturation: put it back to 0 dB."""
        if getattr(self.camera, "getGain", None) is None or self.camera.getGain() == 0:
            return
        self.camera.stopStreaming()                # the grab loop starts it again
        self.camera.setGain(0)

    def auto_step(self, mosaic):
        """Look at one frame taken at the exposure asked for, and ask for a better one or stop."""
        auto, exposure = self.auto, self.applied_exposure_us
        if auto is None or exposure != self.exposure_us:
            return
        if auto["skip"] > 0:                       # frames that were on their way during the change
            auto["skip"] -= 1
            return
        top = int(mosaic.max())
        if top >= SATURATED:                       # how much too long is unknown: step down
            wanted = exposure * (0.25 if (mosaic >= SATURATED).mean() > 0.5 else 0.7)
        else:                                      # linear sensor: aim at the target, 8 times longer at most
            wanted = exposure * min(8.0, (AUTO_TARGET * SATURATED - BLACK) / max(top - BLACK, 1))
        wanted = int(np.clip(round(wanted), *AUTO_RANGE_US))
        close = top < SATURATED and abs(wanted - exposure) <= 0.03 * exposure
        if close or wanted == exposure or auto["steps"] <= 0:
            self.auto = None
            self.reset_focus()                     # the scores of the search frames mean nothing
            verdict = ("" if close else "  (still saturated)" if top >= SATURATED else
                       "  (not enough light)" if exposure == AUTO_RANGE_US[1] else "  (did not settle)")
            self.message = (f"auto exposure: {exposure / 1000:.3g} ms, brightest pixel at "
                            f"{100 * top / SATURATED:.0f}% of full scale{verdict}")
            return
        auto["steps"] -= 1
        auto["skip"] = 1
        self.exposure_us = wanted                  # at once for this thread; the slider follows
        self.schedule_on_main_thread(self.show_exposure, args=[wanted])

    def focus_trace(self):
        """The last focus scores as a small picture: white trace, grey line at the best."""
        width, height = FOCUS_TRACE
        picture = PILImage.new("L", FOCUS_TRACE)
        values = list(self.focus_history)
        low, high = min(values), max(max(values), self.focus_best)
        span = max(high - low, 1e-9)
        y = lambda value: round((height - 5) * (1 - (value - low) / span)) + 2
        draw = ImageDraw.Draw(picture)
        draw.line([(0, y(self.focus_best)), (width, y(self.focus_best))], fill=110)
        if len(values) > 1:
            draw.line([(x, y(value)) for x, value in enumerate(values)], fill=255, width=2)
        return picture

    def show(self, pictures, stats, text, focus_picture, focus_text, focus_best_text):
        self.focus_image.pil_image = focus_picture
        self.focus_image.update_display()
        self.focus_text, self.focus_best_text = focus_text, focus_best_text
        for image, picture in zip(self.images, pictures):
            image.pil_image = picture
            image.update_display()
        for label, stat in zip(self.stat_labels, stats):
            label.text = stat
        self.status_text = text
        self.pending = False

    # -- grab thread: the only one talking to the camera ---------------------- #
    def grab(self):
        applied = None
        while self.running:
            try:
                if self.auto is not None and self.auto.pop("gain", False):
                    self.zero_gain()
                if self.exposure_us != applied:
                    applied = self.exposure_us
                    self.camera.setExposure(applied)     # re-arms a running stream
                self.applied_exposure_us = applied
                if self.wanted != self.camera.streaming:
                    self.camera.startStreaming() if self.wanted else self.camera.stopStreaming()
                if not self.camera.streaming:
                    time.sleep(0.05)
                    continue
                self.grab_one()
            except Exception as error:                   # a timeout stops the stream; the loop starts it again
                self.message = f"{type(error).__name__}: {error}"
                time.sleep(0.5)

    def grab_one(self):
        start = time.perf_counter()
        frame = self.camera.snap()
        snapped = time.perf_counter()
        self.collect(frame.mosaic)
        self.frame_number += 1
        self.latest = (self.frame_number, self.applied_exposure_us, frame.mosaic)
        self.auto_step(frame.mosaic)
        views = [c[::STEP, ::STEP] for c in frame.raw_channels]
        top = max(int(np.percentile(v, 99.5)) for v in views) or 1   # one scale for all four, to keep their ratios (uint32: 4095 * 255 overflows uint16)
        pictures = [PILImage.fromarray((np.minimum(v, top).astype(np.uint32) * 255 // top).astype(np.uint8)) for v in views]
        preview = PolarFrame.from_channels(*views)
        aolp_deg, dolp, lit = preview.aolp, preview.dolp, preview.lit_mask()
        pictures += [preview.color_image(dolp_brightness=self.dolp_brightness), preview.dolp_image()]
        stats = [stats_text(name, v) for name, v in zip(NAMES[:4], views)]
        stats.append(stats_text("AoLP", aolp_deg, lit=lit, circular=True))
        stats.append(stats_text("DoLP", dolp, lit=lit))
        self.focus_value = frame.sharpness
        self.focus_best = max(self.focus_best, self.focus_value)
        self.focus_history.append(self.focus_value)
        focus = [self.focus_trace(), f"{self.focus_value:.3f}", f"best {self.focus_best:.3f}"]
        done = time.perf_counter()
        self.frames_per_second = 1 / (done - start)
        text = (f"{self.frames_per_second:.1f} frames/s   capture {1000 * (snapped - start):.0f} ms"
                f"   to pictures {1000 * (done - snapped):.1f} ms   {self.message}")
        if not self.pending:                      # the window is behind: drop this frame, keep capturing
            self.pending = True
            self.schedule_on_main_thread(self.show, args=[pictures, stats, text, *focus])

    def collect(self, mosaic):
        """Keep the last N frames of the stream, and when a save is waiting for N fresh ones, average and write them."""
        if self.recent.maxlen != self.images_to_save:
            self.recent = deque(self.recent, maxlen=self.images_to_save)
        self.recent.append(mosaic)
        request = self.save
        if request is None:
            return
        request["remaining"] -= 1
        self.message = f"saving {len(self.recent)}/{self.recent.maxlen}"
        if request["remaining"] <= 0:
            try:
                folder = PolarFrame.average(self.recent).save(
                    request["path"], note=f"Average of {len(self.recent)} raw mosaics")
                self.message = f"saved {len(self.recent)}-image average (7 TIFFs) to {folder}"
            except Exception as error:
                self.message = f"could not save: {error}"
            self.save = None

    def stop(self):
        self.running = False
        self.grabber.join()          # let the read in flight finish; shutdownDevice() then stops the stream


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp", type=int, default=10_000, help="exposure in microseconds")
    ap.add_argument("--debug", action="store_true",
                     help="no camera needed: use a synthetic KiraluxDebug scene instead")
    ap.add_argument("--port", type=int, default=8777,
                     help="port of the remote-control server on localhost (-1: no remote control)")
    args = ap.parse_args()

    camera = KiraluxDebug() if args.debug else KiraluxCameraDevice()
    camera.initializeDevice()
    app = ChannelsApp(camera, args.exp)
    if args.port >= 0:
        app.start_remote(port=args.port)
    try:
        app.mainloop()
    finally:
        app.stop()
        camera.shutdownDevice()


if __name__ == "__main__":
    main()
