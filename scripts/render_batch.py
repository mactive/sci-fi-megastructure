"""Run inside Blender. Never save changes to the user's .blend file."""
import json
import os
from pathlib import Path
import sys
import time

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_guard import atomic_json, frame_path, png_ok


def output_nodes(tree, seen):
    if not tree or tree in seen:
        return False
    seen.add(tree)
    return any((node.type == "OUTPUT_FILE" and not node.mute) or
               (node.type == "GROUP" and output_nodes(node.node_tree, seen))
               for node in tree.nodes)


def configure(scene, job):
    r = scene.render
    if r.engine != "CYCLES":
        raise RuntimeError("Save a Cycles scene before using this renderer.")
    if r.use_multiview or r.use_border:
        raise RuntimeError("This tool expects a full, single-view image.")
    for other in bpy.data.scenes:
        tree = getattr(other, "compositing_node_group", None) or getattr(other, "node_tree", None)
        if output_nodes(tree, set()):
            raise RuntimeError("Mute compositor File Output nodes in a copy of the project first.")
    device = job["device"]
    if device == "CPU":
        scene.cycles.device = "CPU"
    elif device != "SCENE":
        pref = bpy.context.preferences.addons["cycles"].preferences
        pref.compute_device_type = device
        pref.refresh_devices()
        available = [d for d in pref.devices if d.type == device]
        if not available:
            raise RuntimeError(f"No {device} device found")
        for d in pref.devices:
            d.use = d.type == device
        scene.cycles.device = "GPU"
    if job["samples"] is not None:
        scene.cycles.samples = job["samples"]
    r.use_persistent_data = False
    r.use_sequencer = False
    r.use_overwrite = False
    r.use_placeholder = False
    r.use_file_extension = True
    r.image_settings.file_format = "PNG"
    scale = job["edge"] / max(r.resolution_x, r.resolution_y)
    size = [round(r.resolution_x * scale), round(r.resolution_y * scale)]
    if min(size) < 4:
        raise RuntimeError("Unsupported aspect ratio.")
    r.resolution_x, r.resolution_y = size
    r.resolution_percentage = 100
    return size


def main():
    job = json.loads(sys.argv[sys.argv.index("--") + 1])
    folder = Path(job["folder"])
    scene = bpy.context.scene
    size = configure(scene, job)
    layout = folder / "size.json"
    if layout.exists() and json.loads(layout.read_text()) != size:
        raise RuntimeError("Output dimensions changed.")
    atomic_json(layout, size)
    print(f"Cycles {size} | persistent={scene.render.use_persistent_data}", flush=True)
    for n in job["frames"]:
        if os.getppid() != job["parent"]:
            raise RuntimeError("Supervisor went away")
        dst = frame_path(folder, n)
        if dst.exists() or dst.is_symlink():
            raise RuntimeError(f"Output appeared while rendering {dst.name}")
        tmp = folder / f".{dst.stem}.{time.time_ns()}.part.png"
        scene.frame_set(n)
        scene.render.filepath = str(tmp)
        result = bpy.ops.render.render(write_still=True)
        if "FINISHED" not in result or not png_ok(tmp, size):
            raise RuntimeError(f"Incomplete frame {n}")
        # Atomic publication on the same filesystem. Never replace an existing frame.
        os.link(tmp, dst)
        tmp.unlink()
        print(f"Checkpoint {n} | {dst.name}", flush=True)


if __name__ == "__main__":
    main()
