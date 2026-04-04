# -*- coding: utf-8 -*-
"""
Import a Disguise / RedSpy FBX camera and align it to a Read node's input/timecode.

What it does:
- Requires exactly one selected node
- Requires it to be a Read node
- Requires Read metadata "input/timecode"
- Prompts for a folder
- Requires exactly one *_dense.csv and one *_ascii.fbx
- Requires both to share the same basename
- Finds the CSV row whose timestamp is nearest to the Read node's input/timecode
- Uses that CSV row's "frame" as StartFrame
- Parses the FBX ASCII animation data to determine which FBX sample matches the CSV
- Parses the FBX key times to determine the actual FBX frame number of that sample
- Imports the FBX as a classic Camera2
- Creates a TimeOffset so the matched FBX frame lands on the first frame of the Nuke script
- Positions the created nodes relative to the selected Read

Notes:
- The provided sample files contain one extra leading FBX sample before CSV row 0.
- For the supplied sample, CSV row 0 maps to FBX sample index 1.
- The script detects this by matching CSV tx against FBX tx.
"""

from __future__ import print_function

import csv
import os
import re

import nuke

try:
    from PySide2 import QtWidgets
except Exception:
    QtWidgets = None


# ---------------------------------------------------------
# UI helpers
# ---------------------------------------------------------

def _message(msg):
    nuke.message(msg)


def _pick_folder():
    """
    Show a folder picker and return the selected path or None.
    """
    if QtWidgets is not None:
        parent = QtWidgets.QApplication.activeWindow()
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            parent,
            "Select folder containing *_dense.csv and *_ascii.fbx"
        )
        if folder:
            return os.path.normpath(folder)

    folder = nuke.getFilename("Select folder", default=os.path.expanduser("~"))
    if folder and os.path.isdir(folder):
        return os.path.normpath(folder)

    return None


# ---------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------

def _get_single_selected_read_with_timecode():
    selected = nuke.selectedNodes()
    if len(selected) != 1:
        raise RuntimeError("Select exactly one node.")

    node = selected[0]
    if node.Class() != "Read":
        raise RuntimeError("The selected node must be a Read node.")

    timecode = node.metadata("input/timecode")
    if not timecode:
        raise RuntimeError('The selected Read node does not contain metadata "input/timecode".')

    return node, str(timecode).strip()


def _find_matching_csv_and_fbx(folder):
    csv_files = [
        f for f in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, f)) and f.endswith("_dense.csv")
    ]
    fbx_files = [
        f for f in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, f)) and f.endswith("_ascii.fbx")
    ]

    if len(csv_files) != 1:
        raise RuntimeError(
            'The selected folder must contain exactly one CSV file ending in "_dense.csv".'
        )

    if len(fbx_files) != 1:
        raise RuntimeError(
            'The selected folder must contain exactly one FBX file ending in "_ascii.fbx".'
        )

    csv_file = csv_files[0]
    fbx_file = fbx_files[0]

    csv_base = csv_file[:-len("_dense.csv")]
    fbx_base = fbx_file[:-len("_ascii.fbx")]

    if csv_base != fbx_base:
        raise RuntimeError(
            "The CSV and FBX basenames do not match.\n\n"
            "Expected the same basename apart from suffixes, for example:\n"
            "  8059L_take_3_dense.csv\n"
            "  8059L_take_3_ascii.fbx"
        )

    return (
        os.path.join(folder, csv_file),
        os.path.join(folder, fbx_file),
        csv_base
    )


# ---------------------------------------------------------
# Time parsing
# ---------------------------------------------------------

def _parse_csv_timestamp_to_seconds(ts):
    """
    Parse CSV timestamps like:
        15:39:17.07
        15:39:17.10
        15:39:17.7
    into seconds-of-day as float.
    """
    ts = str(ts).strip()
    m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?$", ts)
    if not m:
        raise ValueError("Unsupported CSV timestamp format: %r" % ts)

    hh = int(m.group(1))
    mm = int(m.group(2))
    ss = int(m.group(3))
    frac_str = m.group(4) or "0"
    frac = float("0." + frac_str)

    return hh * 3600.0 + mm * 60.0 + ss + frac


def _parse_timecode_to_seconds(tc, fps):
    """
    Parse timecode like:
        15:40:56:03
        15:40:56;03
    into seconds-of-day as float using fps.
    """
    tc = str(tc).strip()
    parts = re.split(r"[:;]", tc)
    if len(parts) != 4:
        raise ValueError("Unsupported timecode format: %r" % tc)

    hh, mm, ss, ff = [int(p) for p in parts]
    return hh * 3600.0 + mm * 60.0 + ss + (float(ff) / float(fps))


# ---------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------

def _load_csv_rows(csv_path):
    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        raise RuntimeError("CSV file is empty: %s" % csv_path)

    required = ["timestamp", "frame", "camera:q_cam.offset.x"]
    missing = [k for k in required if k not in rows[0]]
    if missing:
        raise RuntimeError(
            "CSV is missing required columns:\n%s" % "\n".join("  - " + m for m in missing)
        )

    parsed = []
    for i, row in enumerate(rows):
        try:
            ts_seconds = _parse_csv_timestamp_to_seconds(row["timestamp"])
            frame_num = int(str(row["frame"]).strip())
            tx = float(str(row["camera:q_cam.offset.x"]).strip())
        except Exception as e:
            raise RuntimeError(
                "Failed parsing CSV row %d:\n%s" % (i + 2, str(e))
            )

        parsed.append({
            "row_index": i,
            "timestamp_str": str(row["timestamp"]).strip(),
            "timestamp_seconds": ts_seconds,
            "frame": frame_num,
            "tx": tx,
            "raw": row,
        })

    return parsed


def _find_nearest_csv_row_for_timecode(csv_rows, timecode, fps):
    target_seconds = _parse_timecode_to_seconds(timecode, fps)

    best = None
    best_abs = None

    for row in csv_rows:
        d = abs(row["timestamp_seconds"] - target_seconds)
        if best is None or d < best_abs:
            best = row
            best_abs = d

    if best is None:
        raise RuntimeError("Could not match the Read node timecode against the CSV.")

    return best, best_abs


# ---------------------------------------------------------
# FBX parsing
# ---------------------------------------------------------

def _read_text(path):
    with open(path, "r") as f:
        return f.read()


def _extract_fbx_camera_model_name(fbx_text):
    """
    Gets the first camera model name, e.g. q_cam from:
        Model: 1234, "Model::q_cam", "Camera" {
    """
    m = re.search(r'Model:\s+\d+,\s+"Model::([^"]+)",\s+"Camera"\s*\{', fbx_text)
    if m:
        return m.group(1)
    return None


def _extract_first_property_int(fbx_text, prop_name):
    """
    Extracts integer property values from lines like:
        P: "TimeMode", "enum", "", "",13
    """
    pattern = r'P:\s+"%s"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*(-?\d+)' % re.escape(prop_name)
    m = re.search(pattern, fbx_text)
    if m:
        return int(m.group(1))
    return None


def _extract_keyvalue_arrays(fbx_text):
    """
    Return all KeyValueFloat arrays in file order as lists of floats.
    In the supplied sample, the first array is translation X.
    """
    arrays = []
    pattern = re.compile(
        r'KeyValueFloat:\s+\*(\d+)\s*\{\s*a:\s*([^}]*)\}',
        re.S
    )

    for m in pattern.finditer(fbx_text):
        declared_count = int(m.group(1))
        payload = m.group(2).strip()
        values = []

        if payload:
            for part in payload.replace("\n", "").replace("\r", "").split(","):
                part = part.strip()
                if part:
                    values.append(float(part))

        if len(values) != declared_count:
            raise RuntimeError(
                "FBX parse error: declared %d KeyValueFloat values but parsed %d."
                % (declared_count, len(values))
            )

        arrays.append(values)

    if not arrays:
        raise RuntimeError("No KeyValueFloat arrays were found in the FBX.")

    return arrays


def _extract_keytime_arrays(fbx_text):
    """
    Return all KeyTime arrays in file order as lists of ints.
    In the supplied sample, the first KeyTime array corresponds to the first KeyValueFloat array.
    """
    arrays = []
    pattern = re.compile(
        r'KeyTime:\s+\*(\d+)\s*\{\s*a:\s*([^}]*)\}',
        re.S
    )

    for m in pattern.finditer(fbx_text):
        declared_count = int(m.group(1))
        payload = m.group(2).strip()
        values = []

        if payload:
            for part in payload.replace("\n", "").replace("\r", "").split(","):
                part = part.strip()
                if part:
                    values.append(int(part))

        if len(values) != declared_count:
            raise RuntimeError(
                "FBX parse error: declared %d KeyTime values but parsed %d."
                % (declared_count, len(values))
            )

        arrays.append(values)

    if not arrays:
        raise RuntimeError("No KeyTime arrays were found in the FBX.")

    return arrays


def _fbx_time_mode_to_fps(time_mode, custom_frame_rate=None):
    """
    Map FBX TimeMode enum to fps.

    This mapping is based on common FBX SDK enum values.
    The provided sample file uses TimeMode 13 and its key times line up with 23.976 fps.
    """
    mapping = {
        0: 30.0,       # eDefaultMode (fallback assumption)
        1: 120.0,      # eFrames120
        2: 100.0,      # eFrames100
        3: 60.0,       # eFrames60
        4: 50.0,       # eFrames50
        5: 48.0,       # eFrames48
        6: 30.0,       # eFrames30
        7: 30.0,       # eFrames30Drop
        8: 29.97,      # eNTSCDropFrame
        9: 29.97,      # eNTSCFullFrame
        10: 25.0,      # ePAL
        11: 24.0,      # eFrames24
        12: 1000.0,    # eFrames1000
        13: 23.976,    # observed from provided file
        14: None,      # eCustom
        15: 96.0,      # eFrames96
        16: 72.0,      # eFrames72
        17: 59.94,     # eFrames59dot94
        18: 119.88,    # eFrames119dot88
    }

    if time_mode == 14:
        if custom_frame_rate and custom_frame_rate > 0:
            return float(custom_frame_rate)
        raise RuntimeError("FBX uses custom frame rate, but no valid CustomFrameRate was found.")

    if time_mode in mapping and mapping[time_mode] is not None:
        return float(mapping[time_mode])

    raise RuntimeError("Unsupported or unknown FBX TimeMode: %s" % str(time_mode))


def _fbx_ktime_to_frame_number(ktime, fbx_fps):
    """
    Convert FBX KTime ticks to frame number.

    FBX KTime uses 46186158000 ticks per second.
    Nuke appears to place imported keys on rounded frame numbers in the FBX time domain.
    """
    FBX_TICKS_PER_SECOND = 46186158000.0
    ticks_per_frame = FBX_TICKS_PER_SECOND / float(fbx_fps)
    return int(round(float(ktime) / ticks_per_frame))


def _determine_csv_to_fbx_sample_offset(csv_rows, fbx_tx_values):
    """
    Determine:
        fbx_sample_index = csv_row_index + offset

    by comparing CSV translation X against FBX translation X.
    """
    csv_tx = [r["tx"] for r in csv_rows]
    n_csv = len(csv_tx)
    n_fbx = len(fbx_tx_values)

    if n_fbx < n_csv:
        raise RuntimeError("FBX appears to have fewer tx samples than the CSV.")

    max_offset = min(20, max(0, n_fbx - n_csv))
    candidates = []
    compare_count = min(50, n_csv)

    for offset in range(max_offset + 1):
        total = 0.0
        worst = 0.0

        for i in range(compare_count):
            d = abs(fbx_tx_values[i + offset] - csv_tx[i])
            total += d
            if d > worst:
                worst = d

        avg = total / float(compare_count)
        candidates.append((offset, avg, worst))

    candidates.sort(key=lambda x: (x[1], x[2]))
    best_offset, best_avg, best_worst = candidates[0]

    tol = 1e-4
    full_compare_count = min(200, n_csv)
    mismatches = []

    for i in range(full_compare_count):
        d = abs(fbx_tx_values[i + best_offset] - csv_tx[i])
        if d > tol:
            mismatches.append((i, d))
            if len(mismatches) >= 5:
                break

    if mismatches:
        raise RuntimeError(
            "Could not confidently align CSV rows to FBX samples.\n"
            "Best offset candidate was %d, but it failed validation." % best_offset
        )

    return best_offset, {
        "avg_error": best_avg,
        "worst_error": best_worst,
        "compared_samples": full_compare_count
    }


# ---------------------------------------------------------
# Node creation / positioning
# ---------------------------------------------------------

def _position_node_relative(node, ref_node, dx, dy):
    node.setXpos(int(ref_node.xpos() + dx))
    node.setYpos(int(ref_node.ypos() + dy))


def _import_fbx_camera_with_timeoffset(fbx_path, camera_name_hint, time_offset_value, base_name, read_node):
    """
    Create a classic Camera2, point it at the FBX, and create a TimeOffset below it.
    Also position both relative to the selected Read node.
    """
    cam_name = "%s_cam" % base_name
    to_name = "%s_timeOffset" % base_name

    cam = nuke.nodes.Camera2(name=cam_name)
    _position_node_relative(cam, read_node, 180, 0)

    if "file" not in cam.knobs():
        raise RuntimeError(
            "The created Camera2 node does not have a 'file' knob. "
            "This script expects Nuke's standard FBX-capable classic camera."
        )

    cam["file"].fromUserText(fbx_path)

    if "read_from_file" in cam.knobs():
        cam["read_from_file"].setValue(True)

    if camera_name_hint and "fbx_node_name" in cam.knobs():
        cam["fbx_node_name"].setValue(camera_name_hint)

    if "reload" in cam.knobs():
        try:
            cam["reload"].execute()
        except Exception:
            pass

    time_offset = nuke.nodes.TimeOffset(name=to_name)
    time_offset.setInput(0, cam)
    _position_node_relative(time_offset, cam, 0, 100)

    if "time_offset" not in time_offset.knobs():
        raise RuntimeError("The created TimeOffset node does not have a 'time_offset' knob.")

    time_offset["time_offset"].setValue(int(time_offset_value))

    return cam, time_offset


# ---------------------------------------------------------
# Main
# ---------------------------------------------------------

def import_redspy_fbx_aligned_to_read_timecode():
    try:
        read_node, read_timecode = _get_single_selected_read_with_timecode()

        folder = _pick_folder()
        if not folder:
            return

        csv_path, fbx_path, base_name = _find_matching_csv_and_fbx(folder)

        csv_rows = _load_csv_rows(csv_path)

        # Use Nuke script fps to interpret the Read's input/timecode
        script_fps = float(nuke.root()["fps"].value())

        matched_csv_row, time_diff = _find_nearest_csv_row_for_timecode(
            csv_rows, read_timecode, script_fps
        )

        start_frame_csv = matched_csv_row["frame"]
        matched_csv_index = matched_csv_row["row_index"]

        fbx_text = _read_text(fbx_path)
        fbx_camera_model = _extract_fbx_camera_model_name(fbx_text)

        keyvalue_arrays = _extract_keyvalue_arrays(fbx_text)
        keytime_arrays = _extract_keytime_arrays(fbx_text)

        if len(keytime_arrays) < 1 or len(keyvalue_arrays) < 1:
            raise RuntimeError("FBX does not contain animation curves in the expected format.")

        # In the provided sample, first KeyValueFloat = tx and first KeyTime matches it.
        fbx_tx_values = keyvalue_arrays[0]
        fbx_tx_times = keytime_arrays[0]

        if len(fbx_tx_values) != len(fbx_tx_times):
            raise RuntimeError(
                "FBX parse error: first KeyValueFloat array and first KeyTime array have different lengths."
            )

        csv_to_fbx_offset, offset_info = _determine_csv_to_fbx_sample_offset(
            csv_rows, fbx_tx_values
        )

        matched_fbx_sample_index = matched_csv_index + csv_to_fbx_offset

        if matched_fbx_sample_index < 0 or matched_fbx_sample_index >= len(fbx_tx_times):
            raise RuntimeError("Matched FBX sample index is out of range.")

        # Derive the FBX timeline frame domain from the FBX's own time mode
        time_mode = _extract_first_property_int(fbx_text, "TimeMode")
        custom_frame_rate = _extract_first_property_int(fbx_text, "CustomFrameRate")
        fbx_fps = _fbx_time_mode_to_fps(time_mode, custom_frame_rate)

        matched_fbx_ktime = fbx_tx_times[matched_fbx_sample_index]
        matched_fbx_frame_number = _fbx_ktime_to_frame_number(matched_fbx_ktime, fbx_fps)

        first_fbx_ktime = fbx_tx_times[0]
        first_fbx_frame_number = _fbx_ktime_to_frame_number(first_fbx_ktime, fbx_fps)

        script_first_frame = int(nuke.root()["first_frame"].value())

        # We want the matched FBX frame to land on the first frame of the Nuke script.
        # Nuke TimeOffset uses:
        #   input_frame = output_frame - time_offset
        #
        # Therefore to make source frame S appear at output frame O:
        #   S = O - time_offset
        #   time_offset = O - S
        #
        # Here:
        #   O = script_first_frame
        #   S = matched_fbx_frame_number
        time_offset_value = script_first_frame - matched_fbx_frame_number

        cam, time_offset = _import_fbx_camera_with_timeoffset(
            fbx_path=fbx_path,
            camera_name_hint=fbx_camera_model,
            time_offset_value=time_offset_value,
            base_name=base_name,
            read_node=read_node
        )

        summary = (
            "Imported FBX camera and created TimeOffset.\n\n"
            "Read node timecode: {tc}\n"
            "Matched CSV timestamp: {csv_ts}\n"
            "Matched CSV frame (StartFrame): {start_frame}\n"
            "Matched CSV row index: {csv_idx}\n"
            "Detected CSV->FBX sample offset: {offset}\n"
            "Matched FBX sample index: {fbx_idx}\n"
            "FBX TimeMode: {time_mode}\n"
            "Derived FBX fps: {fbx_fps}\n"
            "First FBX source frame: {first_fbx_frame}\n"
            "Matched FBX source frame: {matched_fbx_frame}\n"
            "Nuke script first frame: {script_first}\n"
            "Applied TimeOffset: {toff}\n"
            "FBX camera model: {fbx_model}\n"
            "Timestamp delta to nearest CSV row: {delta:.6f} seconds\n"
        ).format(
            tc=read_timecode,
            csv_ts=matched_csv_row["timestamp_str"],
            start_frame=start_frame_csv,
            csv_idx=matched_csv_index,
            offset=csv_to_fbx_offset,
            fbx_idx=matched_fbx_sample_index,
            time_mode=time_mode,
            fbx_fps=fbx_fps,
            first_fbx_frame=first_fbx_frame_number,
            matched_fbx_frame=matched_fbx_frame_number,
            script_first=script_first_frame,
            toff=time_offset_value,
            fbx_model=fbx_camera_model or "<unknown>",
            delta=time_diff
        )

        print(summary)
        _message(summary)

        return {
            "read_node": read_node,
            "camera": cam,
            "time_offset": time_offset,
            "csv_path": csv_path,
            "fbx_path": fbx_path,
            "start_frame_csv": start_frame_csv,
            "matched_csv_row": matched_csv_row,
            "csv_to_fbx_offset": csv_to_fbx_offset,
            "matched_fbx_sample_index": matched_fbx_sample_index,
            "matched_fbx_ktime": matched_fbx_ktime,
            "matched_fbx_frame_number": matched_fbx_frame_number,
            "first_fbx_frame_number": first_fbx_frame_number,
            "applied_time_offset": time_offset_value,
            "fbx_camera_model": fbx_camera_model,
            "fbx_fps": fbx_fps,
            "fbx_time_mode": time_mode,
            "offset_info": offset_info,
        }

    except Exception as e:
        _message("Import failed:\n\n%s" % str(e))
        raise


# Run it
import_redspy_fbx_aligned_to_read_timecode()
