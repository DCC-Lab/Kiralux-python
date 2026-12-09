"""Lines that follow the birefringence axis in every aligned section, shown in 3D.

Works on what register_series.py wrote (<series>/registration). In each section, lines
are started on a grid wherever the retardance is high, and stepped along the axis in
both directions until the retardance drops (in the spirit of dMRI tractography, but
within the plane of each section). The sections are then stacked.

    python examples/streamlines_series.py ~/Desktop/Kiralux-series-2026-12-08

The measurement gives the axis modulo 90 degrees: at each point two directions are
possible, one along the fibres and one across. The line starts in the one closest to
the direction of the tissue's own texture (structure tensor of the retardance map),
then, at each step, takes whichever of the candidates is closest to its last step.

The lines stay inside their section: nothing here measures how much a fibre leaves the
plane, so no line joins one section to the next. A fibre going through the plane shows
a low retardance and simply has no line.

Written to <series>/registration (or --out):

    streamlines.html    the lines in 3D, to turn and zoom in a browser (three.js, loaded
                        from the network; the data are inside the file)
    streamlines.png     two fixed views
    streamlines.npz     points (N, 3: x, y, section, in pixels of the volume),
                        lengths (points per line), sections (section index per line)

Colour is the direction of the line in the plane, modulo 180 degrees.
"""
import argparse
import base64
import csv
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from mpl_toolkits.mplot3d.art3d import Line3DCollection
from scipy import ndimage

QUARTER = np.pi / 2


def fields(delta, axis, smooth):
    """(coherent retardance, axis in radians mod 90 deg, texture direction) of one section.

    Angles are counted counter-clockwise as the picture is displayed (y pointing up)."""
    angle = np.radians(4 * axis)                   # period 90 deg -> a full turn
    cosine = ndimage.gaussian_filter(delta * np.cos(angle), smooth)
    sine = ndimage.gaussian_filter(delta * np.sin(angle), smooth)
    coherent = np.hypot(cosine, sine)
    gy, gx = np.gradient(ndimage.gaussian_filter(coherent, smooth))
    jxx, jyy, jxy = (ndimage.gaussian_filter(v, 3 * smooth) for v in (gx * gx, gy * gy, gx * gy))
    texture = -(0.5 * np.arctan2(2 * jxy, jxx - jyy) + QUARTER)   # across the gradient, y up
    return coherent, np.arctan2(sine, cosine) / 4, texture


def follow(coherent, theta, seeds, start, step, steps, floor):
    """Paths (seed, step, xy; NaN once stopped) from `seeds`, leaving at the angles `start`."""
    height, width = coherent.shape
    position, last, alive = seeds.astype(float).copy(), start.copy(), np.ones(len(seeds), bool)
    path = [position.copy()]
    for _ in range(steps):
        iy = np.clip(np.rint(np.nan_to_num(position[:, 1])).astype(int), 0, height - 1)
        ix = np.clip(np.rint(np.nan_to_num(position[:, 0])).astype(int), 0, width - 1)
        angle = theta[iy, ix]
        last = angle + np.rint((last - angle) / QUARTER) * QUARTER      # the candidate closest to the last step
        moved = position + step * np.stack([np.cos(last), -np.sin(last)], axis=1)
        alive &= ((moved[:, 0] >= 0) & (moved[:, 0] < width - 1) & (moved[:, 1] >= 0) & (moved[:, 1] < height - 1)
                  & (coherent[iy, ix] > floor))
        if not alive.any():
            break
        position = np.where(alive[:, None], moved, np.nan)
        path.append(position.copy())
    return np.stack(path, axis=1)


def section_lines(delta, axis, args, rng):
    """The lines of one section: a list of (n, 2) arrays of x, y."""
    coherent, theta, texture = fields(delta, axis, args.smooth)
    ys, xs = np.mgrid[args.spacing // 2:delta.shape[0]:args.spacing, args.spacing // 2:delta.shape[1]:args.spacing]
    keep = coherent[ys, xs] > args.seed
    if not keep.any():
        return []
    seeds = np.stack([xs[keep], ys[keep]], axis=1) + rng.uniform(-0.3, 0.3, (int(keep.sum()), 2)) * args.spacing
    iy, ix = seeds[:, 1].astype(int), seeds[:, 0].astype(int)
    along = theta[iy, ix] + np.rint((texture[iy, ix] - theta[iy, ix]) / QUARTER) * QUARTER
    forward = follow(coherent, theta, seeds, along, args.step, args.steps, args.floor)
    backward = follow(coherent, theta, seeds, along + np.pi, args.step, args.steps, args.floor)
    lines = []
    for one, other in zip(forward, backward):
        line = np.concatenate([other[~np.isnan(other[:, 0])][:0:-1], one[~np.isnan(one[:, 0])]])
        if len(line) * args.step >= args.shortest:
            lines.append(line[::args.keep].astype(np.float32))
    return lines


PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Axis lines - __TITLE__</title>
<style>
  body { margin: 0; background: #000; color: #ddd; font: 13px -apple-system, sans-serif; overflow: hidden; }
  #panel { position: absolute; top: 10px; left: 10px; background: rgba(20,20,20,.8); padding: 10px 12px; border-radius: 6px; }
  #panel label { display: block; margin-top: 6px; } input[type=range] { width: 220px; vertical-align: middle; }
</style></head><body>
<div id="panel"><b>__TITLE__</b><br>__COUNT__ lines in __SECTIONS__ sections. Drag: turn, wheel: zoom, right-drag: move.
  <label>Section spacing <input id="spacing" type="range" min="0.5" max="12" step="0.1" value="__SPACING__"> <span id="spacingValue"></span> px</label>
  <label>Opacity <input id="opacity" type="range" min="0.05" max="1" step="0.05" value="0.45"></label>
  <label>Sections <input id="first" type="range" min="0" max="__LAST__" step="1" value="0" style="width:105px">
                  <input id="last" type="range" min="0" max="__LAST__" step="1" value="__LAST__" style="width:105px"> <span id="range"></span></label>
</div>
<script type="importmap">{"imports": {"three": "https://unpkg.com/three@0.160.0/build/three.module.js",
                                     "three/addons/": "https://unpkg.com/three@0.160.0/examples/jsm/"}}</script>
<script type="module">
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
const bytes = text => Uint8Array.from(atob(text), c => c.charCodeAt(0));
const points = new Int16Array(bytes("__POINTS__").buffer);       // x, y (tenths of a pixel), section
const lengths = new Uint16Array(bytes("__LENGTHS__").buffer);
const colours = bytes("__COLOURS__");
const width = __WIDTH__, height = __HEIGHT__, depth = __SECTIONS__;
let segments = 0; for (const n of lengths) segments += n - 1;
const position = new Float32Array(segments * 6), colour = new Float32Array(segments * 6), slice = new Float32Array(segments * 2);
let p = 0, s = 0;
lengths.forEach((n, line) => {
  for (let i = 0; i < n - 1; i++, s++) for (let end = 0; end < 2; end++) {
    const q = 3 * (p + i + end), o = 6 * s + 3 * end;
    position[o] = points[q] / 10 - width / 2; position[o + 1] = height / 2 - points[q + 1] / 10; position[o + 2] = points[q + 2] - depth / 2;
    for (let c = 0; c < 3; c++) colour[o + c] = colours[3 * line + c] / 255;
    slice[2 * s + end] = points[q + 2];
  }
  p += n;
});
const geometry = new THREE.BufferGeometry();
geometry.setAttribute('position', new THREE.BufferAttribute(position, 3));
geometry.setAttribute('color', new THREE.BufferAttribute(colour, 3));
geometry.setAttribute('slice', new THREE.BufferAttribute(slice, 1));
const material = new THREE.ShaderMaterial({
  uniforms: { opacity: { value: 0.45 }, first: { value: 0 }, last: { value: depth } },
  vertexShader: `attribute float slice; attribute vec3 color; varying vec3 tint; varying float where;
    void main() { tint = color; where = slice; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`,
  fragmentShader: `uniform float opacity, first, last; varying vec3 tint; varying float where;
    void main() { if (where < first - 0.5 || where > last + 0.5) discard; gl_FragColor = vec4(tint, opacity); }`,
  transparent: true, depthWrite: false, blending: THREE.AdditiveBlending });
const lines = new THREE.LineSegments(geometry, material);
const scene = new THREE.Scene(); scene.add(lines);
const box = new THREE.LineSegments(new THREE.EdgesGeometry(new THREE.BoxGeometry(width, height, depth)),
                                   new THREE.LineBasicMaterial({ color: 0x444444 }));
scene.add(box);
const camera = new THREE.PerspectiveCamera(40, innerWidth / innerHeight, 1, 20000);
camera.position.set(-width * 0.9, height * 0.6, width * 1.4);
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(devicePixelRatio); renderer.setSize(innerWidth, innerHeight); document.body.appendChild(renderer.domElement);
const controls = new OrbitControls(camera, renderer.domElement);
const draw = () => renderer.render(scene, camera);
controls.addEventListener('change', draw);
const $ = id => document.getElementById(id);
function update() {
  const spacing = +$('spacing').value; lines.scale.z = box.scale.z = spacing; $('spacingValue').textContent = spacing.toFixed(1);
  material.uniforms.opacity.value = +$('opacity').value;
  const first = Math.min(+$('first').value, +$('last').value), last = Math.max(+$('first').value, +$('last').value);
  material.uniforms.first.value = first; material.uniforms.last.value = last; $('range').textContent = (first + 1) + ' to ' + (last + 1);
  draw();
}
for (const id of ['spacing', 'opacity', 'first', 'last']) $(id).addEventListener('input', update);
addEventListener('resize', () => { camera.aspect = innerWidth / innerHeight; camera.updateProjectionMatrix(); renderer.setSize(innerWidth, innerHeight); draw(); });
update();
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("series", help="folder written by acquire_series.py, already through register_series.py")
    ap.add_argument("--out", help="where to write (default: <series>/registration)")
    ap.add_argument("--seed", type=float, default=3.5, help="retardance above which lines are started, degrees")
    ap.add_argument("--floor", type=float, default=1.2, help="retardance under which a line stops, degrees")
    ap.add_argument("--spacing", type=int, default=5, help="grid of the starting points, pixels of the volume")
    ap.add_argument("--smooth", type=float, default=1.5, help="smoothing of the axis before tracing, pixels")
    ap.add_argument("--step", type=float, default=0.5, help="length of a step, pixels")
    ap.add_argument("--steps", type=int, default=800, help="most steps in each direction")
    ap.add_argument("--shortest", type=float, default=10.0, help="lines shorter than this are dropped, pixels")
    ap.add_argument("--keep", type=int, default=4, help="one point in this many is kept")
    ap.add_argument("--section-spacing", type=float, default=3.0, help="distance between sections in the views, pixels")
    args = ap.parse_args()

    series = os.path.expanduser(args.series)
    out = os.path.expanduser(args.out) if args.out else f"{series}/registration"
    folder = f"{series}/registration"
    delta = np.nan_to_num(np.load(f"{folder}/retardance.npy"))
    axis = np.nan_to_num(np.load(f"{folder}/axis.npy"))
    delta[np.load(f"{folder}/masked.npy")] = 0.0
    with open(f"{folder}/transforms.csv") as file:
        accepted = [row["accepted"] == "1" for row in csv.DictReader(file)]
    depth, height, width = delta.shape

    rng = np.random.default_rng(0)
    points, lengths, sections, colours = [], [], [], []
    for index in range(depth):
        lines = section_lines(delta[index], axis[index], args, rng) if accepted[index] else []
        for line in lines:
            points.append(np.column_stack([line, np.full(len(line), index, np.float32)]))
            lengths.append(len(line))
            sections.append(index)
            end = line[-1] - line[0]
            colours.append(plt.cm.hsv((np.degrees(np.arctan2(-end[1], end[0])) % 180) / 180)[:3])
        print(f"section {index + 1:3d}: {len(lines):4d} lines{'' if accepted[index] else '  (poorly aligned, skipped)'}", flush=True)
    points, lengths = np.concatenate(points), np.array(lengths)
    colours = np.array(colours)
    np.savez_compressed(f"{out}/streamlines.npz", points=points, lengths=lengths, sections=np.array(sections))
    print(f"{len(lengths)} lines, {len(points)} points")

    packed = np.column_stack([np.rint(points[:, :2] * 10), points[:, 2]]).astype("<i2")
    encode = lambda array: base64.b64encode(array.tobytes()).decode()
    page = PAGE
    for key, value in (("TITLE", os.path.basename(series)), ("COUNT", len(lengths)), ("SECTIONS", depth), ("LAST", depth - 1),
                       ("SPACING", args.section_spacing), ("WIDTH", width), ("HEIGHT", height),
                       ("POINTS", encode(packed)), ("LENGTHS", encode(lengths.astype("<u2"))),
                       ("COLOURS", encode((colours * 255).astype(np.uint8)))):
        page = page.replace(f"__{key}__", str(value))
    with open(f"{out}/streamlines.html", "w") as file:
        file.write(page)

    starts = np.concatenate([[0], np.cumsum(lengths)[:-1]])
    chosen = rng.choice(len(lengths), min(len(lengths), 25000), replace=False)
    segments = [points[starts[i]:starts[i] + lengths[i]] * (1, 1, args.section_spacing) for i in chosen]
    fig = plt.figure(figsize=(24, 12), facecolor="black")
    for place, (elevation, azimuth) in enumerate(((25, -60), (60, -100)), start=1):
        ax = fig.add_subplot(1, 2, place, projection="3d", facecolor="black")
        ax.add_collection3d(Line3DCollection([s[:, [0, 2, 1]] for s in segments], colors=colours[chosen], linewidths=0.3, alpha=0.5))
        ax.set_xlim(0, width)
        ax.set_ylim(0, depth * args.section_spacing)
        ax.set_zlim(height, 0)
        ax.set_box_aspect((width, depth * args.section_spacing, height))
        ax.view_init(elevation, azimuth)
        ax.set_axis_off()
    fig.subplots_adjust(0, 0, 1, 1, 0, 0)
    fig.savefig(f"{out}/streamlines.png", dpi=100, facecolor="black")
    print(f"wrote streamlines.html, streamlines.png and streamlines.npz to {out}")


if __name__ == "__main__":
    main()
