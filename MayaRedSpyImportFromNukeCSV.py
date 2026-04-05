# -*- coding: utf-8 -*-
"""
Script 2 - Maya import of RedSpy / Disguise cameras using a Nuke Studio CSV.

What it does
------------
- Prompts for:
    1) a CSV exported from the Nuke Studio / Hiero Script 1
    2) the root folder that contains the RedSpy shot folders
- Sets the Maya timeline to 1001-1100
- Processes the entire CSV
- For each shot row:
    - Resolves the expected shot/take folder and files
    - Loads the matching *_dense.csv
    - Parses the matching *_ascii.fbx
    - Finds the dense.csv row nearest to the shot's "Src In" timecode
    - Aligns dense.csv rows to FBX samples by comparing translation X
    - Imports the FBX camera into Maya using the FBX plugin MEL import path
    - Renames the imported camera transform to a Maya-safe version of:
          [Shot Name]_CAM
      while preserving the full shot identifier. If the name would begin with a digit,
      the script prefixes "cam_" so Maya does not mangle it.
    - Shifts the imported animation so the matched source sample lands on frame 1001

Important implementation notes
------------------------------
- Shot folders are expected to be lower-case scene+shot, e.g. 8059ah
- FBX / dense CSV file names keep the original shot code case from the CSV, e.g.
  8059AF_take_4_ascii.fbx
- Text files are read with encoding fallbacks so Maya on Windows does not choke on
  non-cp1252 bytes.
- FBX import uses MEL FBX commands instead of cmds.file(... type="FBX"), because
  the latter was still launching the interactive importer dialog instead of doing
  a silent import in the tested environment.
"""

from __future__ import print_function

import csv
import io
import os
import re
import traceback

try:
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = None
    mel = None


MAX_ROWS_TO_PROCESS = None
MAYA_TIMELINE_START = 1001
MAYA_TIMELINE_END = 1100
TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "cp1252", "latin-1")
CREATE_CAMERA_SEQUENCER_SHOTS = True


# ---------------------------------------------------------
# Logging / UI helpers
# ---------------------------------------------------------

def _log(msg, warning=False):
    text = "[RedSpyImport] %s" % str(msg)
    print(text)
    if cmds is not None and warning:
        try:
            cmds.warning(text)
        except Exception:
            pass


def _show_dialog(title, message):
    try:
        cmds.confirmDialog(title=title, message=message, button=["OK"])
    except Exception:
        print("%s\n%s" % (title, message))


def _require_maya():
    if cmds is None:
        raise RuntimeError("This script must be run inside Autodesk Maya.")


def _pick_csv_file():
    result = cmds.fileDialog2(
        fileMode=1,
        caption="Select Nuke Studio / Hiero CSV"
    )
    if not result:
        return None
    return os.path.normpath(result[0])


def _pick_folder():
    result = cmds.fileDialog2(
        fileMode=3,
        caption="Select RedSpy root folder"
    )
    if not result:
        return None
    return os.path.normpath(result[0])


# ---------------------------------------------------------
# Timeline / plugin helpers
# ---------------------------------------------------------

def _ensure_fbx_plugin_loaded():
    try:
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            cmds.loadPlugin("fbxmaya", quiet=True)
    except Exception as exc:
        raise RuntimeError("Failed to load Maya FBX plugin 'fbxmaya': %s" % exc)


def _ensure_timeline():
    cmds.playbackOptions(
        minTime=MAYA_TIMELINE_START,
        maxTime=MAYA_TIMELINE_END,
        animationStartTime=MAYA_TIMELINE_START,
        animationEndTime=MAYA_TIMELINE_END
    )
    cmds.currentTime(MAYA_TIMELINE_START, edit=True)


# ---------------------------------------------------------
# Text / CSV loading helpers
# ---------------------------------------------------------

def _read_text_with_fallbacks(path, encodings=TEXT_ENCODINGS):
    with open(path, "rb") as handle:
        data = handle.read()

    last_error = None
    for encoding in encodings:
        try:
            text = data.decode(encoding)
            _log("Loaded text file using encoding: %s | %s" % (encoding, path))
            return text, encoding
        except UnicodeDecodeError as exc:
            last_error = exc

    raise RuntimeError(
        "Failed to decode text file: %s\nLast decode error: %s" % (path, last_error)
    )


def _load_csv_dict_rows(path):
    text, encoding = _read_text_with_fallbacks(path)
    reader = csv.DictReader(io.StringIO(text))
    rows = list(reader)
    fieldnames = list(reader.fieldnames or [])
    return rows, fieldnames, encoding


# ---------------------------------------------------------
# CSV header / naming helpers
# ---------------------------------------------------------

def _normalize_key(name):
    if name is None:
        return ""
    s = str(name).strip().lower()
    s = s.replace("&", "and")
    s = re.sub(r"[\s_\-()/]+", "", s)
    return s


def _build_normalized_row(raw_row):
    normalized = {}
    for key, value in raw_row.items():
        normalized[_normalize_key(key)] = value
    return normalized


def _first_present(row, aliases, default=""):
    for alias in aliases:
        key = _normalize_key(alias)
        if key in row:
            value = row[key]
            if value is not None and str(value).strip() != "":
                return str(value).strip()
    return default


def _parse_shot_name(shot_name):
    """
    Parse shot names like:
        8059_VFX010_8059B-02-Q
        8059_VFX010_8059AC-02-Q
    """
    shot_name = str(shot_name).strip()
    pattern = re.compile(
        r"^(?P<scene>\d+)_VFX(?P<vfx>\d+)_(?P<scene2>\d+)(?P<shot>[A-Za-z]{1,2})-(?P<take>\d+)-(?P<camera>[A-Za-z0-9]+)$"
    )
    m = pattern.match(shot_name)
    if not m:
        raise ValueError("Shot name does not match expected pattern: %r" % shot_name)

    scene = m.group("scene")
    scene2 = m.group("scene2")
    if scene != scene2:
        raise ValueError(
            "Shot name scene values do not match: %r -> %s vs %s" % (shot_name, scene, scene2)
        )

    return {
        "shot_name": shot_name,
        "scene_number": scene,
        "vfx_id": "VFX%s" % m.group("vfx"),
        "shot_code": m.group("shot"),
        "take_number": m.group("take"),
        "camera_code": m.group("camera"),
    }


def _normalize_vfx_id(vfx_value):
    v = str(vfx_value).strip()
    if not v:
        return v
    m = re.match(r"^vfx(\d+)$", v, re.IGNORECASE)
    if m:
        return "VFX%s" % m.group(1)
    if re.match(r"^\d+$", v):
        return "VFX%s" % v
    return v.upper()


def _zero_pad_take_for_shot_name(take_value):
    try:
        return "%02d" % int(str(take_value).strip())
    except Exception:
        return str(take_value).strip()


def _sanitize_maya_name(name):
    name = str(name).strip()
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "camera"
    if not re.match(r"^[A-Za-z_]", cleaned):
        cleaned = "cam_" + cleaned
    return cleaned


def _make_maya_camera_name(shot_name):
    return _sanitize_maya_name("%s_CAM" % str(shot_name).strip())


def _make_maya_shot_name(shot_name):
    return _sanitize_maya_name("%s_SHOT" % str(shot_name).strip())


def _parse_optional_int(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(round(float(text)))
    except Exception:
        return None


def _resolve_import_csv_row(raw_row, line_number):
    row = _build_normalized_row(raw_row)

    shot_name = _first_present(row, ["Shot Name", "shot_name", "name"])
    parsed_from_name = None

    if shot_name:
        parsed_from_name = _parse_shot_name(shot_name)

    scene_number = _first_present(row, ["Scene Number", "Scene", "scene_number", "scene"])
    vfx_id = _first_present(row, ["VFX ID", "VFX Id", "vfx_id", "vfx"])
    shot_code = _first_present(row, ["Shot Code", "shot_code", "shot"])
    take_number = _first_present(row, ["Take Number", "take_number", "take"])
    camera_code = _first_present(row, ["Camera Code", "camera_code", "camera"])

    if parsed_from_name:
        scene_number = scene_number or parsed_from_name["scene_number"]
        vfx_id = vfx_id or parsed_from_name["vfx_id"]
        shot_code = shot_code or parsed_from_name["shot_code"]
        take_number = take_number or parsed_from_name["take_number"]
        camera_code = camera_code or parsed_from_name["camera_code"]

    if not shot_name:
        if not all([scene_number, vfx_id, shot_code, take_number, camera_code]):
            raise RuntimeError(
                "CSV row %d is missing naming data and no valid shot name was available." % line_number
            )
        shot_name = "%s_%s_%s%s-%s-%s" % (
            scene_number,
            _normalize_vfx_id(vfx_id),
            scene_number,
            shot_code,
            _zero_pad_take_for_shot_name(take_number),
            camera_code
        )

    src_in = _first_present(row, ["Src In", "start timecode", "start_timecode", "src_in"])
    src_out = _first_present(row, ["Src Out", "end timecode", "end_timecode", "src_out"])
    dst_in = _first_present(row, ["Dst In", "dst_in"])
    dst_out = _first_present(row, ["Dst Out", "dst_out"])
    timeline_length = _parse_optional_int(_first_present(
        row,
        [
            "Timeline shot length (in frames)",
            "Timeline Shot Length (in Frames)",
            "Timeline shot length",
            "timeline_shot_length_frames",
            "timeline_shot_length",
            "timeline_length",
            "shot_length",
        ]
    ))

    if timeline_length is None:
        dst_in_int = _parse_optional_int(dst_in)
        dst_out_int = _parse_optional_int(dst_out)
        if dst_in_int is not None and dst_out_int is not None and dst_out_int >= dst_in_int:
            timeline_length = (dst_out_int - dst_in_int) + 1

    if not src_in:
        raise RuntimeError("CSV row %d is missing 'Src In' / start timecode." % line_number)

    if not scene_number or not shot_code or not take_number:
        parsed = _parse_shot_name(shot_name)
        scene_number = scene_number or parsed["scene_number"]
        vfx_id = vfx_id or parsed["vfx_id"]
        shot_code = shot_code or parsed["shot_code"]
        take_number = take_number or parsed["take_number"]
        camera_code = camera_code or parsed["camera_code"]

    return {
        "line_number": line_number,
        "raw_row": raw_row,
        "shot_name": shot_name,
        "scene_number": str(scene_number).strip(),
        "vfx_id": _normalize_vfx_id(vfx_id),
        "shot_code": str(shot_code).strip(),
        "take_number": str(take_number).strip(),
        "camera_code": str(camera_code).strip(),
        "src_in": str(src_in).strip(),
        "src_out": str(src_out).strip(),
        "dst_in": str(dst_in).strip(),
        "dst_out": str(dst_out).strip(),
        "timeline_length": timeline_length,
    }


def _load_import_csv(import_csv_path, max_rows=MAX_ROWS_TO_PROCESS):
    raw_rows, fieldnames, encoding = _load_csv_dict_rows(import_csv_path)

    if not raw_rows:
        raise RuntimeError("Import CSV is empty: %s" % import_csv_path)

    _log("Loaded ImportCSV using encoding: %s | %s" % (encoding, import_csv_path))

    rows_to_use = raw_rows if max_rows in (None, 0) else raw_rows[:max_rows]

    parsed = []
    for index, raw_row in enumerate(rows_to_use, start=2):
        parsed.append(_resolve_import_csv_row(raw_row, index))

    return parsed


# ---------------------------------------------------------
# Shot / file resolution
# ---------------------------------------------------------

def _take_as_int(take_value):
    return int(str(take_value).strip())


def _build_expected_paths(root_folder, shot_row):
    scene = shot_row["scene_number"]
    shot_code = shot_row["shot_code"]
    take_int = _take_as_int(shot_row["take_number"])

    shot_folder_name = "%s%s" % (scene, shot_code.lower())
    take_folder_name = "take_%d" % take_int
    base_name = "%s%s_take_%d" % (scene, shot_code, take_int)

    shot_folder = os.path.join(root_folder, shot_folder_name)
    take_folder = os.path.join(shot_folder, take_folder_name)
    dense_csv_path = os.path.join(take_folder, base_name + "_dense.csv")
    fbx_path = os.path.join(take_folder, base_name + "_ascii.fbx")

    return {
        "shot_folder_name": shot_folder_name,
        "take_int": take_int,
        "shot_folder": shot_folder,
        "take_folder": take_folder,
        "dense_csv_path": dense_csv_path,
        "fbx_path": fbx_path,
        "base_name": base_name,
    }


# ---------------------------------------------------------
# Time parsing
# ---------------------------------------------------------

def _parse_csv_timestamp_to_seconds(ts):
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
    tc = str(tc).strip()
    parts = re.split(r"[:;]", tc)
    if len(parts) != 4:
        raise ValueError("Unsupported timecode format: %r" % tc)

    hh, mm, ss, ff = [int(p) for p in parts]
    return hh * 3600.0 + mm * 60.0 + ss + (float(ff) / float(fps))


# ---------------------------------------------------------
# Dense CSV parsing
# ---------------------------------------------------------

def _find_dense_tx_column(fieldnames):
    if not fieldnames:
        return None

    exact = "camera:q_cam.offset.x"
    for name in fieldnames:
        if str(name).strip() == exact:
            return name

    normalized = {}
    for name in fieldnames:
        normalized[_normalize_key(name)] = name

    for probe in [
        "camera:q_cam.offset.x",
        "cameraoffsetx",
        "offsetx",
        "cameraqcamoffsetx",
    ]:
        key = _normalize_key(probe)
        if key in normalized:
            return normalized[key]

    regex = re.compile(r"^camera:.*\.offset\.x$", re.IGNORECASE)
    for name in fieldnames:
        if regex.match(str(name).strip()):
            return name

    for name in fieldnames:
        if str(name).strip().lower().endswith(".offset.x"):
            return name

    return None


def _load_dense_csv_rows(csv_path):
    rows, fieldnames, encoding = _load_csv_dict_rows(csv_path)

    if not rows:
        raise RuntimeError("Dense CSV is empty: %s" % csv_path)

    _log("Loaded dense CSV using encoding: %s | %s" % (encoding, csv_path))

    tx_column = _find_dense_tx_column(fieldnames)
    required = ["timestamp", "frame"]
    missing = [name for name in required if name not in fieldnames]
    if missing:
        raise RuntimeError(
            "Dense CSV is missing required columns: %s" % ", ".join(missing)
        )
    if not tx_column:
        raise RuntimeError(
            "Dense CSV is missing a translation-X column. Expected 'camera:q_cam.offset.x' "
            "or another 'camera:*.offset.x' column."
        )

    parsed = []
    for i, row in enumerate(rows):
        try:
            ts_seconds = _parse_csv_timestamp_to_seconds(row["timestamp"])
            frame_num = int(str(row["frame"]).strip())
            tx = float(str(row[tx_column]).strip())
        except Exception as exc:
            raise RuntimeError("Failed parsing dense CSV row %d in %s: %s" % (i + 2, csv_path, exc))

        parsed.append({
            "row_index": i,
            "timestamp_str": str(row["timestamp"]).strip(),
            "timestamp_seconds": ts_seconds,
            "frame": frame_num,
            "tx": tx,
            "raw": row,
        })

    return parsed, tx_column


def _find_nearest_csv_row_for_timecode(csv_rows, timecode, fps):
    target_seconds = _parse_timecode_to_seconds(timecode, fps)

    best = None
    best_abs = None

    for row in csv_rows:
        diff = abs(row["timestamp_seconds"] - target_seconds)
        if best is None or diff < best_abs:
            best = row
            best_abs = diff

    if best is None:
        raise RuntimeError("Could not match the shot start timecode against the dense CSV.")

    return best, best_abs


# ---------------------------------------------------------
# FBX parsing
# ---------------------------------------------------------

def _read_text(path):
    return _read_text_with_fallbacks(path)[0]


def _extract_fbx_camera_model_name(fbx_text):
    m = re.search(r'Model:\s+\d+,\s+"Model::([^"]+)",\s+"Camera"\s*\{', fbx_text)
    if m:
        return m.group(1)
    return None


def _extract_first_property_int(fbx_text, prop_name):
    pattern = (
        r'P:\s+"%s"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*(-?\d+)'
        % re.escape(prop_name)
    )
    m = re.search(pattern, fbx_text)
    if m:
        return int(m.group(1))
    return None


def _extract_first_property_float(fbx_text, prop_name):
    pattern = (
        r'P:\s+"%s"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*"[^"]*"\s*,\s*(-?\d+(?:\.\d+)?)'
        % re.escape(prop_name)
    )
    m = re.search(pattern, fbx_text)
    if m:
        return float(m.group(1))
    return None


def _extract_keyvalue_arrays(fbx_text):
    arrays = []
    pattern = re.compile(
        r"KeyValueFloat:\s+\*(\d+)\s*\{\s*a:\s*([^}]*)\}",
        re.S
    )

    for match in pattern.finditer(fbx_text):
        declared_count = int(match.group(1))
        payload = match.group(2).strip()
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
    arrays = []
    pattern = re.compile(
        r"KeyTime:\s+\*(\d+)\s*\{\s*a:\s*([^}]*)\}",
        re.S
    )

    for match in pattern.finditer(fbx_text):
        declared_count = int(match.group(1))
        payload = match.group(2).strip()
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
    mapping = {
        0: 30.0,
        1: 120.0,
        2: 100.0,
        3: 60.0,
        4: 50.0,
        5: 48.0,
        6: 30.0,
        7: 30.0,
        8: 29.97,
        9: 29.97,
        10: 25.0,
        11: 24.0,
        12: 1000.0,
        13: 23.976,
        14: None,
        15: 96.0,
        16: 72.0,
        17: 59.94,
        18: 119.88,
    }

    if time_mode == 14:
        if custom_frame_rate and custom_frame_rate > 0:
            return float(custom_frame_rate)
        raise RuntimeError("FBX uses custom frame rate, but no valid CustomFrameRate was found.")

    if time_mode in mapping and mapping[time_mode] is not None:
        return float(mapping[time_mode])

    raise RuntimeError("Unsupported or unknown FBX TimeMode: %s" % str(time_mode))


def _fbx_ktime_to_frame_number(ktime, fbx_fps):
    FBX_TICKS_PER_SECOND = 46186158000.0
    ticks_per_frame = FBX_TICKS_PER_SECOND / float(fbx_fps)
    return float(ktime) / ticks_per_frame


def _score_curve_offset(csv_values, fbx_values, offset, focus_index, local_radius=60, broad_radius=240):
    def _window_stats(radius):
        start = max(0, int(focus_index) - int(radius))
        end = min(len(csv_values) - 1, int(focus_index) + int(radius))

        count = 0
        total = 0.0
        worst = 0.0

        for csv_index in range(start, end + 1):
            fbx_index = csv_index + offset
            if 0 <= fbx_index < len(fbx_values):
                diff = abs(float(fbx_values[fbx_index]) - float(csv_values[csv_index]))
                count += 1
                total += diff
                if diff > worst:
                    worst = diff

        avg = (total / float(count)) if count else float("inf")
        return {
            "count": count,
            "avg": avg,
            "worst": worst,
            "start": start,
            "end": end,
        }

    local_stats = _window_stats(local_radius)
    broad_stats = _window_stats(broad_radius)

    min_overlap = max(4, min(12, local_radius * 2 + 1, len(csv_values)))

    return {
        "offset": offset,
        "local_count": local_stats["count"],
        "local_avg": local_stats["avg"],
        "local_worst": local_stats["worst"],
        "broad_count": broad_stats["count"],
        "broad_avg": broad_stats["avg"],
        "broad_worst": broad_stats["worst"],
        "min_overlap": min_overlap,
    }


def _find_best_fbx_tx_curve_and_offset(csv_rows, keyvalue_arrays, keytime_arrays, matched_csv_index):
    csv_tx = [row["tx"] for row in csv_rows]

    if not csv_tx:
        raise RuntimeError("Dense CSV contains no translation-X samples.")

    candidates = []
    curve_count = min(len(keyvalue_arrays), len(keytime_arrays))

    for curve_index in range(curve_count):
        curve_values = keyvalue_arrays[curve_index]
        curve_times = keytime_arrays[curve_index]

        if len(curve_values) != len(curve_times):
            continue
        if not curve_values:
            continue

        min_offset = -int(matched_csv_index)
        max_offset = len(curve_values) - 1 - int(matched_csv_index)

        if min_offset > max_offset:
            continue

        for offset in range(min_offset, max_offset + 1):
            stats = _score_curve_offset(
                csv_values=csv_tx,
                fbx_values=curve_values,
                offset=offset,
                focus_index=matched_csv_index
            )

            if stats["local_count"] < stats["min_overlap"]:
                continue

            candidates.append({
                "curve_index": curve_index,
                "curve_values": curve_values,
                "curve_times": curve_times,
                "offset": offset,
                "local_count": stats["local_count"],
                "local_avg": stats["local_avg"],
                "local_worst": stats["local_worst"],
                "broad_count": stats["broad_count"],
                "broad_avg": stats["broad_avg"],
                "broad_worst": stats["broad_worst"],
            })

    if not candidates:
        raise RuntimeError(
            "Could not find any FBX curve/offset pairing with enough overlap to match the dense CSV around row %d."
            % int(matched_csv_index)
        )

    candidates.sort(
        key=lambda item: (
            item["local_avg"],
            item["local_worst"],
            -item["local_count"],
            item["broad_avg"],
            item["broad_worst"],
            -item["broad_count"],
            item["curve_index"],
            abs(item["offset"]),
        )
    )

    best = candidates[0]
    second = candidates[1] if len(candidates) > 1 else None

    confidence = "high"
    if second is not None:
        if best["local_avg"] > 1e-4:
            confidence = "medium"
        if second["local_avg"] <= 0:
            confidence = "low"
        elif (best["local_avg"] / max(second["local_avg"], 1e-12)) > 0.8:
            confidence = "medium"
        if best["local_avg"] > 1e-2:
            confidence = "low"

    return {
        "curve_index": best["curve_index"],
        "curve_values": best["curve_values"],
        "curve_times": best["curve_times"],
        "offset": best["offset"],
        "confidence": confidence,
        "local_count": best["local_count"],
        "local_avg": best["local_avg"],
        "local_worst": best["local_worst"],
        "broad_count": best["broad_count"],
        "broad_avg": best["broad_avg"],
        "broad_worst": best["broad_worst"],
        "competing_candidates": len(candidates),
        "runner_up_curve_index": None if second is None else second["curve_index"],
        "runner_up_offset": None if second is None else second["offset"],
        "runner_up_local_avg": None if second is None else second["local_avg"],
    }


def _find_nearest_value(values, target):
    if not values:
        raise RuntimeError("Cannot search an empty list for nearest value.")
    return min(values, key=lambda value: abs(float(value) - float(target)))


# ---------------------------------------------------------
# Maya import / animation helpers
# ---------------------------------------------------------

def _escape_for_mel_path(path):
    return path.replace("\\", "/").replace('"', '\\"')


def _import_fbx_via_mel(fbx_path):
    """
    Import FBX through the FBX plugin MEL commands instead of cmds.file(type="FBX"),
    because the latter was still launching the interactive importer dialog.

    Returns:
        (scene_delta_nodes, mel_command_log)
    """
    before_scene = set(cmds.ls(long=True) or [])
    mel_commands = []

    def _mel(command):
        mel_commands.append(command)
        return mel.eval(command)

    safe_path = _escape_for_mel_path(fbx_path)

    try:
        _mel("FBXResetImport;")
    except Exception:
        pass

    settings = [
        'FBXImportMode -v "add";',
        'FBXImportFillTimeline -v false;',
        'FBXImportGenerateLog -v false;',
    ]

    for command in settings:
        try:
            _mel(command)
        except Exception:
            _log("FBX MEL setting failed (continuing): %s" % command, warning=True)

    import_command = 'FBXImport -f "%s";' % safe_path
    _mel(import_command)

    after_scene = set(cmds.ls(long=True) or [])
    scene_delta_nodes = sorted(after_scene - before_scene)
    return scene_delta_nodes, mel_commands


def _expand_with_descendants(nodes):
    expanded = []
    seen = set()

    for node in cmds.ls(list(nodes or []), long=True) or []:
        if node in seen:
            continue
        expanded.append(node)
        seen.add(node)

        try:
            descendants = cmds.listRelatives(node, allDescendents=True, fullPath=True) or []
        except Exception:
            descendants = []

        for child in descendants:
            if child not in seen:
                expanded.append(child)
                seen.add(child)

    return expanded


def _find_imported_camera(scene_delta_nodes):
    expanded = _expand_with_descendants(scene_delta_nodes)

    camera_shapes = []
    for node in expanded:
        try:
            if cmds.objExists(node) and cmds.nodeType(node) == "camera":
                camera_shapes.append(node)
        except Exception:
            pass

    if not camera_shapes:
        transforms = []
        for node in expanded:
            try:
                if cmds.objExists(node) and cmds.nodeType(node) == "transform":
                    transforms.append(node)
            except Exception:
                pass

        for transform in transforms:
            try:
                shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            except Exception:
                shapes = []
            for shape in shapes:
                try:
                    if cmds.objExists(shape) and cmds.nodeType(shape) == "camera":
                        camera_shapes.append(shape)
                except Exception:
                    pass

    camera_shapes = sorted(set(camera_shapes))
    if not camera_shapes:
        return None, None

    camera_shape = camera_shapes[0]
    parents = cmds.listRelatives(camera_shape, parent=True, fullPath=True) or []
    camera_transform = parents[0] if parents else None
    return camera_transform, camera_shape


def _rename_camera_transform(camera_transform, shot_name):
    if not camera_transform or not cmds.objExists(camera_transform):
        raise RuntimeError("Cannot rename camera: transform was not found.")

    desired_name = _make_maya_camera_name(shot_name)

    try:
        renamed = cmds.rename(camera_transform, desired_name)
    except Exception as exc:
        fallback = _sanitize_maya_name(desired_name)
        _log(
            "Maya rejected preferred camera name %r (%s). Falling back to %r."
            % (desired_name, exc, fallback),
            warning=True
        )
        renamed = cmds.rename(camera_transform, fallback)

    if renamed != desired_name:
        _log(
            "Camera name was adjusted by Maya. Requested %r, got %r."
            % (desired_name, renamed),
            warning=True
        )

    return renamed


def _get_anim_curve_for_plug(plug):
    curves = cmds.listConnections(plug, source=True, destination=False) or []
    anim_curves = [c for c in curves if cmds.objExists(c) and cmds.nodeType(c).startswith("animCurve")]
    return anim_curves[0] if anim_curves else None


def _get_key_times(anim_curve):
    if not anim_curve or not cmds.objExists(anim_curve):
        return []
    times = cmds.keyframe(anim_curve, query=True, timeChange=True) or []
    return list(times)


def _get_imported_translate_x_anim_curve(camera_transform):
    if not camera_transform or not cmds.objExists(camera_transform):
        return None
    return _get_anim_curve_for_plug(camera_transform + ".translateX")


def _collect_imported_anim_curves(scene_delta_nodes):
    curves = []
    for node in cmds.ls(list(scene_delta_nodes or []), long=True) or []:
        try:
            if cmds.objExists(node) and cmds.nodeType(node).startswith("animCurve"):
                curves.append(node)
        except Exception:
            pass

    expanded = _expand_with_descendants(scene_delta_nodes)
    for node in expanded:
        try:
            if cmds.objExists(node) and cmds.nodeType(node).startswith("animCurve"):
                curves.append(node)
        except Exception:
            pass

    return sorted(set(curves))


def _shift_anim_curves(anim_curves, delta):
    if not anim_curves:
        raise RuntimeError("No imported animCurves were found to shift.")
    for curve in anim_curves:
        cmds.keyframe(curve, edit=True, relative=True, timeChange=delta)


def _create_camera_sequencer_shot(camera_transform, camera_shape, shot_row, row_index):
    timeline_length = shot_row.get("timeline_length")
    if not CREATE_CAMERA_SEQUENCER_SHOTS:
        return None
    if not timeline_length or timeline_length <= 0:
        _log(
            "Skipping Shot creation for %s because no valid timeline length was found in the CSV."
            % shot_row["shot_name"],
            warning=True
        )
        return None

    shot_start = MAYA_TIMELINE_START
    shot_end = MAYA_TIMELINE_START + int(timeline_length) - 1
    track_number = int(row_index) + 1
    shot_node_name = _make_maya_shot_name(shot_row["shot_name"])

    attempts = [
        dict(name=shot_node_name, currentCamera=camera_transform, startTime=shot_start, endTime=shot_end,
             sequenceStartTime=shot_start, sequenceEndTime=shot_end, track=track_number),
        dict(currentCamera=camera_transform, startTime=shot_start, endTime=shot_end,
             sequenceStartTime=shot_start, sequenceEndTime=shot_end, track=track_number),
        dict(name=shot_node_name, currentCamera=camera_shape, startTime=shot_start, endTime=shot_end,
             sequenceStartTime=shot_start, sequenceEndTime=shot_end, track=track_number),
        dict(currentCamera=camera_shape, startTime=shot_start, endTime=shot_end,
             sequenceStartTime=shot_start, sequenceEndTime=shot_end, track=track_number),
    ]

    last_error = None
    created = None
    for kwargs in attempts:
        try:
            created = cmds.shot(**kwargs)
            if created:
                break
        except Exception as exc:
            last_error = exc

    if not created:
        raise RuntimeError(
            "Failed to create Camera Sequencer Shot for %s. Last error: %s"
            % (shot_row["shot_name"], last_error)
        )

    if created != shot_node_name:
        try:
            created = cmds.rename(created, shot_node_name)
        except Exception:
            pass

    _log(
        "Created Shot %s | camera=%s | track=%d | start=%d | end=%d | length=%d"
        % (created, camera_transform, track_number, shot_start, shot_end, int(timeline_length))
    )

    return {
        "shot_node": created,
        "shot_start": shot_start,
        "shot_end": shot_end,
        "track": track_number,
        "timeline_length": int(timeline_length),
    }


# ---------------------------------------------------------
# Per-shot processing
# ---------------------------------------------------------

def _process_single_shot(root_folder, shot_row, row_index):
    expected = _build_expected_paths(root_folder, shot_row)

    shot_label = "%s (CSV line %d)" % (shot_row["shot_name"], shot_row["line_number"])
    _log("Processing %s" % shot_label)

    if not os.path.isdir(expected["shot_folder"]):
        _log("Missing shot folder: %s" % expected["shot_folder"], warning=True)
        return {
            "status": "missing_shot_folder",
            "shot_name": shot_row["shot_name"],
            "details": expected,
        }

    if not os.path.isdir(expected["take_folder"]):
        _log("Missing take folder: %s" % expected["take_folder"], warning=True)
        return {
            "status": "missing_take_folder",
            "shot_name": shot_row["shot_name"],
            "details": expected,
        }

    if not os.path.isfile(expected["dense_csv_path"]):
        _log("Missing dense CSV: %s" % expected["dense_csv_path"], warning=True)
        return {
            "status": "missing_dense_csv",
            "shot_name": shot_row["shot_name"],
            "details": expected,
        }

    if not os.path.isfile(expected["fbx_path"]):
        _log("Missing ASCII FBX: %s" % expected["fbx_path"], warning=True)
        return {
            "status": "missing_fbx",
            "shot_name": shot_row["shot_name"],
            "details": expected,
        }

    dense_rows, tx_column = _load_dense_csv_rows(expected["dense_csv_path"])

    fbx_text = _read_text(expected["fbx_path"])
    fbx_camera_model = _extract_fbx_camera_model_name(fbx_text)

    time_mode = _extract_first_property_int(fbx_text, "TimeMode")
    custom_frame_rate = _extract_first_property_float(fbx_text, "CustomFrameRate")
    fbx_fps = _fbx_time_mode_to_fps(time_mode, custom_frame_rate)

    matched_csv_row, time_diff = _find_nearest_csv_row_for_timecode(
        dense_rows,
        shot_row["src_in"],
        fbx_fps
    )

    start_frame_csv = matched_csv_row["frame"]
    matched_csv_index = matched_csv_row["row_index"]

    keyvalue_arrays = _extract_keyvalue_arrays(fbx_text)
    keytime_arrays = _extract_keytime_arrays(fbx_text)

    if not keyvalue_arrays or not keytime_arrays:
        raise RuntimeError("FBX does not contain animation curves in the expected format.")

    curve_match = _find_best_fbx_tx_curve_and_offset(
        csv_rows=dense_rows,
        keyvalue_arrays=keyvalue_arrays,
        keytime_arrays=keytime_arrays,
        matched_csv_index=matched_csv_index
    )

    fbx_tx_values = curve_match["curve_values"]
    fbx_tx_times = curve_match["curve_times"]
    chosen_curve_index = curve_match["curve_index"]
    csv_to_fbx_offset = curve_match["offset"]

    matched_fbx_sample_index = matched_csv_index + csv_to_fbx_offset
    if matched_fbx_sample_index < 0 or matched_fbx_sample_index >= len(fbx_tx_times):
        raise RuntimeError("Matched FBX sample index is out of range.")

    matched_fbx_ktime = fbx_tx_times[matched_fbx_sample_index]
    matched_fbx_frame_number = _fbx_ktime_to_frame_number(matched_fbx_ktime, fbx_fps)

    _log(
        "Selected FBX curve index %d for tx matching | offset=%d | confidence=%s | local overlap=%d | local avg error=%.8f"
        % (
            chosen_curve_index,
            csv_to_fbx_offset,
            curve_match["confidence"],
            curve_match["local_count"],
            curve_match["local_avg"]
        )
    )

    if curve_match["confidence"] != "high":
        _log(
            "FBX tx match confidence for %s is %s. Using best-fit curve anyway."
            % (shot_row["shot_name"], curve_match["confidence"]),
            warning=True
        )

    scene_delta_nodes, mel_commands = _import_fbx_via_mel(expected["fbx_path"])

    _log(
        "FBX MEL import created %d scene-delta node(s)." % len(scene_delta_nodes)
    )

    camera_transform, camera_shape = _find_imported_camera(scene_delta_nodes)
    if not camera_transform or not camera_shape:
        sample_nodes = scene_delta_nodes[:20]
        raise RuntimeError(
            "No camera was found among the imported FBX nodes. "
            "scene_delta=%d, sample scene-delta nodes=%r, mel_commands=%r"
            % (len(scene_delta_nodes), sample_nodes, mel_commands)
        )

    camera_transform = _rename_camera_transform(camera_transform, shot_row["shot_name"])

    tx_anim_curve = _get_imported_translate_x_anim_curve(camera_transform)
    if not tx_anim_curve:
        raise RuntimeError(
            "Could not find translateX animation on the imported camera transform: %s" % camera_transform
        )

    imported_key_times = _get_key_times(tx_anim_curve)
    if not imported_key_times:
        raise RuntimeError("Imported translateX animation curve has no keys: %s" % tx_anim_curve)

    if matched_fbx_sample_index >= len(imported_key_times):
        _log(
            "Imported translateX key count (%d) is shorter than the chosen FBX sample index (%d). Falling back to nearest imported key by frame/time."
            % (len(imported_key_times), matched_fbx_sample_index),
            warning=True
        )
        imported_matched_key_time = _find_nearest_value(imported_key_times, matched_fbx_frame_number)
    else:
        imported_matched_key_time = imported_key_times[matched_fbx_sample_index]
    shift_delta = MAYA_TIMELINE_START - imported_matched_key_time

    anim_curves = _collect_imported_anim_curves(scene_delta_nodes)
    _shift_anim_curves(anim_curves, shift_delta)

    _log(
        "Imported %s | dense row %d -> FBX sample %d | imported key %.6f -> shifted by %.6f to land on %d"
        % (
            shot_row["shot_name"],
            matched_csv_index,
            matched_fbx_sample_index,
            imported_matched_key_time,
            shift_delta,
            MAYA_TIMELINE_START
        )
    )

    shot_info = _create_camera_sequencer_shot(
        camera_transform=camera_transform,
        camera_shape=camera_shape,
        shot_row=shot_row,
        row_index=row_index,
    )

    return {
        "status": "ok",
        "shot_name": shot_row["shot_name"],
        "camera_transform": camera_transform,
        "camera_shape": camera_shape,
        "dense_csv_path": expected["dense_csv_path"],
        "fbx_path": expected["fbx_path"],
        "fbx_camera_model": fbx_camera_model,
        "dense_tx_column": tx_column,
        "fbx_fps": fbx_fps,
        "fbx_time_mode": time_mode,
        "matched_csv_timestamp": matched_csv_row["timestamp_str"],
        "matched_csv_row_index": matched_csv_index,
        "matched_csv_frame": start_frame_csv,
        "csv_to_fbx_offset": csv_to_fbx_offset,
        "curve_match": curve_match,
        "matched_fbx_curve_index": chosen_curve_index,
        "matched_fbx_sample_index": matched_fbx_sample_index,
        "matched_fbx_ktime": matched_fbx_ktime,
        "matched_fbx_frame_number": matched_fbx_frame_number,
        "imported_matched_key_time": imported_matched_key_time,
        "applied_shift_delta": shift_delta,
        "src_in": shot_row["src_in"],
        "time_diff_seconds": time_diff,
        "timeline_length": shot_row.get("timeline_length"),
        "shot_info": shot_info,
    }


# ---------------------------------------------------------
# Main
# ---------------------------------------------------------

def import_redspy_cameras_from_nuke_csv():
    _require_maya()
    _ensure_fbx_plugin_loaded()
    _ensure_timeline()

    import_csv_path = _pick_csv_file()
    if not import_csv_path:
        _log("Cancelled: no import CSV selected.")
        return None

    root_folder = _pick_folder()
    if not root_folder:
        _log("Cancelled: no RedSpy root folder selected.")
        return None

    shot_rows = _load_import_csv(import_csv_path, max_rows=MAX_ROWS_TO_PROCESS)

    _log("Timeline forced to %d-%d." % (MAYA_TIMELINE_START, MAYA_TIMELINE_END))
    _log(
        "Loaded %d CSV row(s). Processing the full CSV."
        % len(shot_rows)
    )

    results = []
    for index, shot_row in enumerate(shot_rows):
        try:
            result = _process_single_shot(root_folder, shot_row, index)
        except Exception as exc:
            _log(
                "FAILED for %s: %s" % (shot_row["shot_name"], exc),
                warning=True
            )
            traceback.print_exc()
            result = {
                "status": "error",
                "shot_name": shot_row["shot_name"],
                "error": str(exc),
                "traceback": traceback.format_exc(),
            }
        results.append(result)

    ok_count = len([r for r in results if r.get("status") == "ok"])
    fail_count = len(results) - ok_count

    summary_lines = [
        "Done.",
        "Processed rows: %d" % len(results),
        "Succeeded: %d" % ok_count,
        "Failed / skipped: %d" % fail_count,
        "",
        "See the Script Editor for the detailed paper trail."
    ]

    summary = "\n".join(summary_lines)
    _log(summary)
    _show_dialog("RedSpy Camera Import", summary)

    return {
        "import_csv_path": import_csv_path,
        "root_folder": root_folder,
        "results": results,
    }


# Run
import_redspy_cameras_from_nuke_csv()
