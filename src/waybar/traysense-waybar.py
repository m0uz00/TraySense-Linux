#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

GLYPHS = {
    "cpu": "\U000F035B",
    "ram": "\U000F061A",
    "gpu": "\U000F08B9",
    "ssd": "\U000F02CA",
}

GLYPH_COLORS = {
    "cpu": "#50BEFF",
    "ram": "#B991FF",
    "gpu": "#76D75A",
}

SSD_HEAT = (
    (55.0, "#3CAAFF"),
    (70.0, "#46D26E"),
    (80.0, "#FACD32"),
    (90.0, "#FF8728"),
)
SSD_HEAT_TOP = "#FF2D2D"
SSD_UNAVAILABLE = "#8C8C8C"

VRAM_COLOR = "#76D75A"
CPU_GPU_WARN = "#FFAA37"
CPU_GPU_CRIT = "#FF4B41"
SSD_WARN = "#FFAA37"
SSD_CRIT = "#FF4B41"

KNOWN_KEYS = (
    "CPU",
    "CPU temp",
    "RAM",
    "Disk",
    "VRAM",
    "GPU temp",
    "GPU usage",
    "SSD temp",
)

NUMBER = re.compile(r"^-?\d+(?:[.,]\d+)?")

STATE_DIR = Path("/tmp/traysense-waybar")
CACHE_FILE = STATE_DIR / "sample.json"
LOCK_FILE = STATE_DIR / "sample.lock"
CACHE_TTL = 0.9
ICON_SOURCE = Path(__file__).resolve().parents[2] / "src" / "icons"


def find_binary():
    env = os.environ.get("TRAYSENSE_BIN")
    if env:
        candidate = Path(env)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate

    found = shutil.which("TraySense")
    if found:
        return Path(found)

    candidate = Path(__file__).resolve().parents[2] / "build" / "TraySense"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate

    candidate = Path.home() / ".local" / "bin" / "TraySense"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate

    return None


def read_metrics(binary):
    try:
        result = subprocess.run(
            [str(binary), "--once"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
    except Exception:
        return None

    if result.returncode != 0:
        return None

    values = {}
    raw = {}
    for line in result.stdout.splitlines():
        if ": " not in line:
            continue
        key, value = line.split(": ", 1)
        key = key.strip()
        value = value.strip()
        match = NUMBER.match(value)
        values[key] = float(match.group().replace(",", ".")) if match else -1.0
        raw[key] = value
    return values, raw


def ensure_state_dir():
    try:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = STATE_DIR.stat()
        if stat.st_uid != os.getuid():
            return None
        if stat.st_mode & 0o077:
            os.chmod(STATE_DIR, 0o700)
    except OSError:
        return None
    return STATE_DIR


def install_icon(name, source_name):
    source = ICON_SOURCE / (source_name + ".svg")
    target = STATE_DIR / (name + ".svg")
    try:
        data = source.read_bytes()
    except OSError:
        return
    try:
        if target.is_file() and target.read_bytes() == data:
            return
        temporary = STATE_DIR / ("." + name + "." + str(os.getpid()) + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except OSError:
        pass


def ssd_icon_name(value):
    if value < 0:
        return "disk-gray"
    for index, (limit, _color) in enumerate(SSD_HEAT):
        if value < limit:
            return "disk-hot-%d" % index
    return "disk-hot-4"


def update_icons(values):
    if ensure_state_dir() is None:
        return
    install_icon(
        "cpu", "cpu-blue" if values.get("CPU", -1.0) >= 0 else "cpu-gray")
    install_icon(
        "ram", "ram-purple" if values.get("RAM", -1.0) >= 0 else "ram-gray")
    install_icon(
        "gpu", "gpu-green" if values.get("GPU usage", -1.0) >= 0 else "gpu-gray")
    install_icon("ssd", ssd_icon_name(values.get("SSD temp", -1.0)))


def load_cache(binary):
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("time"):
        return None
    if data.get("binary") != str(binary):
        return None
    if time.time() - data["time"] > CACHE_TTL:
        return None
    if not data.get("ok"):
        return {"ok": False}
    values = data.get("values")
    raw = data.get("raw")
    if not isinstance(values, dict) or not isinstance(raw, dict):
        return None
    return {"ok": True, "values": values, "raw": raw}


def save_cache(sample, binary):
    payload = {
        "time": time.time(),
        "ok": sample is not None,
        "binary": str(binary),
    }
    if sample is not None:
        payload["values"], payload["raw"] = sample
    try:
        temporary = STATE_DIR / (".sample." + str(os.getpid()) + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, CACHE_FILE)
    except OSError:
        pass


def cached_sample(binary):
    if ensure_state_dir() is None:
        return read_metrics(binary)

    cached = load_cache(binary)
    if cached is not None:
        if not cached["ok"]:
            return None
        return cached["values"], cached["raw"]

    try:
        with open(LOCK_FILE, "a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cached = load_cache(binary)
            if cached is not None:
                if not cached["ok"]:
                    return None
                return cached["values"], cached["raw"]
            sample = read_metrics(binary)
            save_cache(sample, binary)
            return sample
    except OSError:
        return read_metrics(binary)


def percent(value):
    return "--" if value < 0 else str(int(value + 0.5)) + "%"


def degrees(value):
    return "--" if value < 0 else str(int(value + 0.5)) + "\u00b0"


def span(text, color):
    return "<span foreground='%s'>%s</span>" % (color, text)


def temp_color(value, ssd):
    if value < 0:
        return None
    critical = SSD_CRIT if ssd else CPU_GPU_CRIT
    hot = SSD_WARN if ssd else CPU_GPU_WARN
    limit_critical = 75.0 if ssd else 90.0
    limit_hot = 65.0 if ssd else 80.0
    if value >= limit_critical:
        return critical
    if value >= limit_hot:
        return hot
    return None


def temp_span(value, ssd):
    text = degrees(value)
    color = temp_color(value, ssd)
    return span(text, color) if color else text


def ssd_glyph_color(value):
    if value < 0:
        return SSD_UNAVAILABLE
    for limit, color in SSD_HEAT:
        if value < limit:
            return color
    return SSD_HEAT_TOP


def no_icons_requested(opts):
    if opts.no_icons:
        return True
    env = os.environ.get("TRAYSENSE_NO_ICONS", "").strip().lower()
    return env not in ("", "0", "false", "no", "off")


def group_label(icons, key, color):
    if icons:
        return span(GLYPHS[key], color)
    return key.upper()


def build_text(values, icons):
    cpu = values.get("CPU", -1.0)
    cpu_temp = values.get("CPU temp", -1.0)
    ram = values.get("RAM", -1.0)
    gpu = values.get("GPU usage", -1.0)
    gpu_temp = values.get("GPU temp", -1.0)
    vram = values.get("VRAM", -1.0)
    ssd = values.get("SSD temp", -1.0)

    groups = []

    cpu_temp_text = temp_span(cpu_temp, False)
    groups.append("%s %s %s" % (
        group_label(icons, "cpu", GLYPH_COLORS["cpu"]),
        percent(cpu),
        cpu_temp_text,
    ))

    groups.append("%s %s" % (
        group_label(icons, "ram", GLYPH_COLORS["ram"]),
        percent(ram),
    ))

    vram_text = percent(vram)
    if vram >= 0:
        vram_text = span(vram_text, VRAM_COLOR)
    groups.append("%s %s %s VRAM %s" % (
        group_label(icons, "gpu", GLYPH_COLORS["gpu"]),
        percent(gpu),
        temp_span(gpu_temp, False),
        vram_text,
    ))

    groups.append("%s %s" % (
        group_label(icons, "ssd", ssd_glyph_color(ssd)),
        temp_span(ssd, True),
    ))

    return "  ".join(groups)


def build_part_text(values, part):
    if part == "cpu":
        return "%s %s" % (
            percent(values.get("CPU", -1.0)),
            temp_span(values.get("CPU temp", -1.0), False),
        )
    if part == "ram":
        return percent(values.get("RAM", -1.0))
    if part == "gpu":
        vram_text = percent(values.get("VRAM", -1.0))
        if values.get("VRAM", -1.0) >= 0:
            vram_text = span(vram_text, VRAM_COLOR)
        return "%s %s VRAM %s" % (
            percent(values.get("GPU usage", -1.0)),
            temp_span(values.get("GPU temp", -1.0), False),
            vram_text,
        )
    return temp_span(values.get("SSD temp", -1.0), True)


def build_alt(values):
    cpu = values.get("CPU", -1.0)
    cpu_temp = values.get("CPU temp", -1.0)
    ram = values.get("RAM", -1.0)
    gpu = values.get("GPU usage", -1.0)
    gpu_temp = values.get("GPU temp", -1.0)
    vram = values.get("VRAM", -1.0)
    ssd = values.get("SSD temp", -1.0)
    return "CPU %s %s  RAM %s  GPU %s %s VRAM %s  SSD %s" % (
        percent(cpu),
        degrees(cpu_temp),
        percent(ram),
        percent(gpu),
        degrees(gpu_temp),
        percent(vram),
        degrees(ssd),
    )


def build_tooltip(values, raw):
    cpu = values.get("CPU", -1.0)
    cpu_temp = values.get("CPU temp", -1.0)
    ram = values.get("RAM", -1.0)
    gpu = values.get("GPU usage", -1.0)
    gpu_temp = values.get("GPU temp", -1.0)
    vram = values.get("VRAM", -1.0)
    ssd = values.get("SSD temp", -1.0)
    disk = values.get("Disk", -1.0)

    lines = [
        "CPU: %s %s" % (percent(cpu), degrees(cpu_temp)),
        "RAM: %s" % percent(ram),
        "GPU: %s %s" % (percent(gpu), degrees(gpu_temp)),
        "VRAM: %s" % percent(vram),
        "SSD: %s" % degrees(ssd),
        "Disk: %s" % percent(disk),
    ]

    for key, value in raw.items():
        if key not in KNOWN_KEYS:
            lines.append("%s: %s" % (key, value))

    return "\r".join(lines)


def build_classes(values, part=None):
    classes = ["traysense"]
    if part:
        classes.append(part)
    if not values:
        classes.extend(("error", "unavailable"))
        return classes

    temps = (
        (values.get("CPU temp", -1.0), False),
        (values.get("GPU temp", -1.0), False),
        (values.get("SSD temp", -1.0), True),
    )
    severity = 0
    for value, ssd in temps:
        if value < 0:
            continue
        color = temp_color(value, ssd)
        if color in (SSD_CRIT, CPU_GPU_CRIT):
            severity = max(severity, 2)
        elif color is not None:
            severity = max(severity, 1)
    if severity == 2:
        classes.append("critical")
    elif severity == 1:
        classes.append("hot")

    if all(values.get(key, -1.0) < 0 for key in KNOWN_KEYS):
        classes.append("unavailable")
    return classes


def emit(payload):
    try:
        sys.stdout.write(json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        return 0
    return 0


def error_payload(detail, part=None):
    text = "TraySense: --" if part in (None, "cpu") else "--"
    classes = ["traysense"]
    if part:
        classes.append(part)
    classes.extend(("error", "unavailable"))
    return {
        "text": text,
        "alt": text,
        "tooltip": "\r".join((
            "TraySense: binary not found or failed",
            detail,
            "Set TRAYSENSE_BIN to the backend path.",
        )),
        "class": classes,
    }


def main():
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--no-icons", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--part", choices=("cpu", "ram", "gpu", "ssd"),
        help="emit one metric group for the official-icon layout")
    opts = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    binary = find_binary()
    if opts.part:
        if binary is None:
            update_icons({})
            if opts.debug:
                sys.stderr.write("traysense: no backend binary found\n")
            return emit(error_payload(
                "No executable TraySense was found.", opts.part))

        sample = cached_sample(binary)
        if sample is None:
            update_icons({})
            if opts.debug:
                sys.stderr.write("traysense: backend failed: %s\n" % binary)
            return emit(error_payload(
                "Backend failed: %s" % binary, opts.part))

        values, raw = sample
        update_icons(values)
        if opts.debug:
            sys.stderr.write(json.dumps(
                {"part": opts.part, "values": values}, ensure_ascii=False) + "\n")
        return emit({
            "text": build_part_text(values, opts.part),
            "alt": build_alt(values),
            "tooltip": build_tooltip(values, raw),
            "class": build_classes(values, opts.part),
        })

    if binary is None:
        if opts.debug:
            sys.stderr.write("traysense: no backend binary found\n")
        return emit(error_payload("No executable TraySense was found."))

    sample = read_metrics(binary)
    if sample is None:
        if opts.debug:
            sys.stderr.write("traysense: backend failed: %s\n" % binary)
        return emit(error_payload("Backend failed: %s" % binary))

    values, raw = sample
    if opts.debug:
        sys.stderr.write(json.dumps(
            {"values": values, "raw": raw}, ensure_ascii=False) + "\n")

    icons = not no_icons_requested(opts)
    payload = {
        "text": build_text(values, icons),
        "alt": build_alt(values),
        "tooltip": build_tooltip(values, raw),
        "class": build_classes(values),
    }
    return emit(payload)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
