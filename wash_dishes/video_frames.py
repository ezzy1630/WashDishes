"""Sample actual camera pictures and preserve their presentation timestamps."""
import math
import re
import subprocess
from functools import lru_cache


@lru_cache(maxsize=1)
def passthrough_option() -> str:
    """Use FFmpeg's per-output option when available. JetPack can ship the older global one."""
    try:
        help_text = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-h", "long"], stderr=subprocess.STDOUT, timeout=3
        )
    except (OSError, subprocess.SubprocessError):
        return "-fps_mode"
    return "-fps_mode" if b"-fps_mode" in help_text else "-vsync"


def source_frame_filter(fps: float) -> str:
    """Choose the first actual frame per time bucket without filling recording gaps."""
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("Frame sampling rate must be positive and finite")
    return f"select='isnan(prev_selected_t)+gt(floor(t*{fps}+1e-6),floor(prev_selected_t*{fps}+1e-6))'"


def timestamped_jpegs(result):
    times = re.findall(rb"\bpts_time:\s*([-+.\deE]+)", result.stderr)
    pictures = re.finditer(b"\xff\xd8.*?\xff\xd9", result.stdout, re.DOTALL)
    for at, picture in zip(times, pictures, strict=True):
        yield float(at), picture.group()
