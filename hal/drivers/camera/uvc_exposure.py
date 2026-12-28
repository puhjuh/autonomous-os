"""Read and set the active USB camera's V4L2 exposure controls."""
import re
import subprocess


def _run(node, *args):
    try:
        return subprocess.run(["v4l2-ctl", "-d", node, *args], capture_output=True,
                              text=True, timeout=2, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError("USB camera exposure control is unavailable") from exc


def read_exposure(node):
    controls = _run(node, "--list-ctrls")
    match = re.search(r"^\s*exposure_time_absolute\s+[^\n]*min=(\d+)\s+max=(\d+)\s+step=(\d+)[^\n]*value=(\d+)", controls, re.M)
    mode = re.search(r"^\s*auto_exposure\s+[^\n]*value=(\d+)", controls, re.M)
    if not match or not mode:
        raise OSError("This USB camera does not expose manual exposure")
    low, high, step, value = map(int, match.groups())
    return {"supported": True, "mode": "manual" if int(mode.group(1)) == 1 else "auto",
            "value": value, "min": low, "max": high, "step": step, "unit_us": 100}


def set_exposure(node, patch):
    if not isinstance(patch, dict) or set(patch) - {"mode", "value"}:
        raise ValueError("Expected an exposure mode and optional value")
    mode = patch.get("mode")
    if mode not in ("auto", "manual"):
        raise ValueError("Exposure mode must be auto or manual")
    current = read_exposure(node)
    if mode == "auto":
        _run(node, "--set-ctrl=auto_exposure=3")
    else:
        value = patch.get("value")
        if (type(value) is not int or not current["min"] <= value <= current["max"]
                or (value - current["min"]) % current["step"]):
            raise ValueError("Exposure time is outside the camera's supported range")
        _run(node, "--set-ctrl=auto_exposure=1")
        try:
            _run(node, f"--set-ctrl=exposure_time_absolute={value}")
        except OSError:
            if current["mode"] == "auto":
                _run(node, "--set-ctrl=auto_exposure=3")
            raise
    return read_exposure(node)
