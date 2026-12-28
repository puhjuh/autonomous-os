"""Persistent, live controls for the target box and center follower."""
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class TrackingControls(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    easing: Literal["off", "exponential", "smooth_damp"] = "exponential"
    smoothing_time_s: float = Field(default=0.3, ge=0, le=2, allow_inf_nan=False)
    jump_debounce_s: float = Field(default=0.1, ge=0, le=0.5, allow_inf_nan=False)


class TrackingControlStore:
    def __init__(self, path: Path | None = None):
        state_dir = Path(os.environ.get("HAL_STATE_DIR") or
                         Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "lamp")
        self.path = path or Path(os.environ.get("HAL_TRACKING_CONTROLS_PATH") or
                                 state_dir / "tracking-controls.json")
        self._lock = threading.Lock()
        self._settings = TrackingControls()
        try:
            self._settings = TrackingControls.model_validate_json(self.path.read_text())
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logger.warning("Could not load tracking controls; using defaults: %s", exc)

    def get(self) -> TrackingControls:
        with self._lock:
            return self._settings

    def set(self, patch: dict) -> TrackingControls:
        patch = dict(patch)
        reset = patch.pop("reset", False)
        if type(reset) is not bool:
            raise ValueError("reset must be a boolean")
        with self._lock:
            values = TrackingControls().model_dump() if reset else self._settings.model_dump()
            settings = TrackingControls.model_validate(values | patch)
            # Save before publishing: failed writes leave the live values intact.
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".tracking-controls-")
            try:
                with os.fdopen(fd, "w") as output:
                    output.write(settings.model_dump_json())
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self._settings = settings
            return settings
