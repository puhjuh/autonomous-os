"""Camera route handlers -- all /camera/* endpoints."""

import os
import time

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse

import hal.app_state as state
from hal.models import CameraInfoResponse, CameraZoomRequest, StatusResponse
from hal.config import CAMERA_WIDTH, CAMERA_HEIGHT

router = APIRouter(tags=["Camera"])

# Lazy import -- cv2 may not be available
cv2 = None
try:
    import cv2
except ImportError:
    pass


def _camera_info_payload() -> dict:
    """Build the CameraInfoResponse dict from current device + state."""
    available = state.camera_capture is not None and cv2 is not None
    cap = state.camera_capture
    actual_w = getattr(cap, "actual_width", None) if available else None
    actual_h = getattr(cap, "actual_height", None) if available else None
    actual_fps = getattr(cap, "actual_fps", None) if available else None
    return {
        "available": available,
        # Prefer the device-negotiated mode; fall back to configured values
        # until the capture loop has reported (e.g. camera disabled at boot).
        "width": actual_w if actual_w else (CAMERA_WIDTH if available else None),
        "height": actual_h if actual_h else (CAMERA_HEIGHT if available else None),
        "fps": actual_fps,
        "disabled": state._camera_disabled,
        "manual_override": state._camera_manual_override,
        "zoom": getattr(cap, "zoom", 1.0) if available else 1.0,
    }


@router.get("/camera", response_model=CameraInfoResponse)
def get_camera_info():
    """Get camera availability, negotiated resolution, FPS, zoom."""
    return _camera_info_payload()


@router.get("/camera/devices")
def get_camera_devices():
    """List connected USB capture devices plus selected and active camera."""
    cap = state.camera_capture
    if cap is None or not callable(getattr(cap, "camera_devices", None)):
        return {"supported": False, "devices": [], "selected": None, "active": None}
    return cap.camera_devices()


@router.post("/camera/devices")
def set_camera_device(patch: dict):
    """Select an enumerated camera, or null for automatic newest-device mode."""
    cap = state.camera_capture
    if cap is None or not callable(getattr(cap, "select_camera_device", None)):
        raise HTTPException(400, "USB camera selection is unavailable")
    if set(patch) != {"id"} or (patch["id"] is not None and not isinstance(patch["id"], str)):
        raise HTTPException(422, "Expected id (an attached camera ID or null)")
    try:
        return cap.select_camera_device(patch["id"])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/camera/controls")
def get_camera_controls():
    """Report available CSI camera controls and measured delivery telemetry."""
    cap = state.camera_capture
    if cap is None or not callable(getattr(cap, "get_controls", None)):
        return {"supported": False, "settings": {}, "defaults": {}}
    return cap.get_controls()


@router.post("/camera/controls")
def set_camera_controls(patch: dict):
    """Validate, persist and apply a partial settings update without enabling capture."""
    cap = state.camera_capture
    if cap is None or not callable(getattr(cap, "set_controls", None)):
        raise HTTPException(400, "Camera controls are not supported by this camera")
    try:
        return cap.set_controls(patch)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        state.logger.warning("Could not persist camera controls: %s", exc)
        raise HTTPException(500, "Could not save camera controls") from exc


@router.get("/camera/mount")
def get_camera_mount():
    """Report the mount correction applied to the most recent USB frame."""
    cap = state.camera_capture
    angle = getattr(cap, "applied_mount", None)
    stamp = getattr(cap, "last_frame_ts", 0.0) if angle is not None else 0.0
    return {"rotation": angle, "frame": stamp}


@router.get("/camera/uvc-exposure")
def get_uvc_exposure():
    """Read the active USB camera's real exposure control."""
    node = getattr(state.camera_capture, "active_video_device", None)
    if not node:
        return {"supported": False}
    from hal.drivers.camera.uvc_exposure import read_exposure
    try:
        return read_exposure(node)
    except OSError:
        return {"supported": False}


@router.post("/camera/uvc-exposure")
def set_uvc_exposure(patch: dict):
    """Apply manual exposure or return the active USB camera to auto."""
    node = getattr(state.camera_capture, "active_video_device", None)
    if not node:
        raise HTTPException(400, "USB camera exposure is not available")
    from hal.drivers.camera.uvc_exposure import set_exposure
    try:
        return set_exposure(node, patch)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/camera/zoom", response_model=CameraInfoResponse)
def set_camera_zoom(req: CameraZoomRequest):
    """Set digital zoom factor (1.0 = no zoom, applies to all frame consumers).

    Side effect: zoom > 1 narrows the FOV seen by sensing (face recog, motion,
    pose, emotion) and tracking. Use for focusing on a small subject (e.g.
    laptop screen in a video call); set back to 1.0 to restore wide view.
    """
    if not state.camera_capture:
        raise HTTPException(503, "Camera not available")
    state.camera_capture.zoom = req.zoom
    state.logger.info("Camera zoom set to %.2f", req.zoom)
    return _camera_info_payload()


@router.post("/camera/disable", response_model=StatusResponse)
def disable_camera():
    """Stop the camera capture loop (manual). Sets manual override."""
    if not state.camera_capture:
        raise HTTPException(503, "Camera not available")
    if state._camera_disabled:
        # An explicit disable owns an already scene-disabled camera too.
        if state.always_awake_enabled() and not state._camera_manual_override:
            state._camera_manual_override = True
            state._persist_camera_state()
        return {"status": "already_disabled"}
    state._camera_disabled = True
    state._camera_manual_override = True
    if state.tracker_service:
        state.tracker_service.stop()
    state.camera_capture.stop()
    state._persist_camera_state()
    state.logger.info("Camera disabled by user (manual override set)")
    return {"status": "ok"}


@router.post("/camera/enable", response_model=StatusResponse)
def enable_camera():
    """Restart the camera capture loop (manual). Clears manual override."""
    if not state.camera_capture:
        raise HTTPException(503, "Camera not available")
    if not state._camera_disabled:
        return {"status": "already_enabled"}
    state._camera_disabled = False
    state._camera_manual_override = False
    state.camera_capture.start()
    state._persist_camera_state()
    state.logger.info("Camera re-enabled by user (manual override cleared)")
    return {"status": "ok"}


@router.get("/camera/snapshot")
def camera_snapshot(
    save: bool = False,
    width: int | None = Query(default=None, ge=1, le=4096, description="Resize output width (preserves aspect ratio). Capped at source width — never upscales."),
    height: int | None = Query(default=None, ge=1, le=4096, description="Resize output height (preserves aspect ratio). Capped at source height — never upscales."),
    quality: int = Query(default=85, ge=1, le=100, description="JPEG quality 1-100."),
):
    """Capture a single JPEG frame from the camera (freezes servos for stability).

    Optional resize: pass width and/or height to downscale the output. Aspect
    ratio is preserved; if both given, the frame is fit inside the requested
    box. Upscaling above source is not allowed (just blurs without detail) —
    requests above source are clamped.
    """
    if not state.camera_capture or cv2 is None:
        raise HTTPException(503, "Camera not available")

    # Lazy import: video_capture_device imports cv2 at module level, and this
    # route module must stay importable on cv2-less devices (server.py imports
    # it unconditionally). Guarded by the cv2 check above.
    from hal.drivers.camera.video_capture_device import capture_still

    was_disabled = state._camera_disabled
    if was_disabled:
        state.camera_capture.start()

    try:
        # Freezes servos (animation loop + tracker worker, when the device has
        # them) and waits for a frame captured after the arm went quiet, using
        # frame/bus-write timestamps instead of a blind sleep. Zero added
        # latency when the servos are already still. animation_service is None
        # on servo-less devices — capture_still then just grabs the frame.
        frame = capture_still(
            state.camera_capture,
            state.animation_service,
            settle_s=0.3,
            timeout_s=2.5,
        )
        if frame is None:
            raise HTTPException(500, "Failed to capture frame")
    finally:
        if was_disabled:
            state.camera_capture.stop()

    if width is not None or height is not None:
        src_h, src_w = frame.shape[:2]
        # Compute target scale honoring aspect ratio, clamped so we never
        # upscale (digital upscale adds no detail, only blur).
        scale_w = (width / src_w) if width else 1.0
        scale_h = (height / src_h) if height else 1.0
        if width and height:
            scale = min(scale_w, scale_h)
        else:
            scale = scale_w if width else scale_h
        scale = min(scale, 1.0)
        if scale < 1.0:
            new_w = max(1, int(src_w * scale))
            new_h = max(1, int(src_h * scale))
            frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)

    _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])

    if not save:
        return Response(content=buf.tobytes(), media_type="image/jpeg")

    os.makedirs(state._SNAPSHOT_DIR, exist_ok=True)
    filename = f"snap_{int(time.time() * 1000)}.jpg"
    filepath = os.path.join(state._SNAPSHOT_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(buf.tobytes())
    state._snapshot_paths.append(filepath)

    while len(state._snapshot_paths) > state._SNAPSHOT_MAX:
        oldest = state._snapshot_paths.pop(0)
        try:
            os.remove(oldest)
        except OSError:
            pass

    return JSONResponse({"path": filepath})


@router.get("/camera/stream")
def camera_stream():
    """MJPEG stream from the camera."""
    if not state.camera_capture or cv2 is None or state._camera_disabled:
        raise HTTPException(503, "Camera disabled" if state._camera_disabled else "Camera not available")

    stream_fps = float(os.environ.get("HAL_CAMERA_STREAM_FPS", "10"))
    stream_width = int(os.environ.get("HAL_CAMERA_STREAM_WIDTH", "320"))
    stream_quality = int(os.environ.get("HAL_CAMERA_STREAM_JPEG_QUALITY", "65"))
    min_interval_s = 1.0 / stream_fps if stream_fps > 0 else 0.0

    def generate():
        state.camera_capture.acquire_consumer()
        try:
            last_sent_s = 0.0
            while not state._camera_disabled:
                if min_interval_s > 0:
                    now_s = time.time()
                    elapsed_s = now_s - last_sent_s
                    if elapsed_s < min_interval_s:
                        time.sleep(min(0.01, min_interval_s - elapsed_s))
                        continue

                # Count frame processing inside the pacing interval instead of
                # adding JPEG encoding time to every requested frame period.
                last_sent_s = time.time()
                frame = state.camera_capture.last_frame
                if frame is None:
                    time.sleep(0.05)
                    continue

                # Draw tracking bbox overlay if active
                if state.tracker_service and state.tracker_service.is_tracking:
                    ts = state.tracker_service.status
                    bbox = ts.get("bbox")
                    if bbox:
                        x, y, w, h = bbox
                        cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
                        cv2.circle(frame, (round(x + w / 2), round(y + h / 2)),
                                   7, (0, 255, 0), 2)
                        fh, fw = frame.shape[:2]
                        cv2.drawMarker(frame, (fw // 2, fh // 2), (255, 255, 255),
                                       cv2.MARKER_CROSS, 24, 2)
                        label = ts.get("target") or "tracking"
                        cv2.putText(frame, label, (x, y - 8),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)

                if stream_width and frame.shape[1] > stream_width:
                    scale = stream_width / float(frame.shape[1])
                    frame = cv2.resize(
                        frame,
                        None,
                        fx=scale,
                        fy=scale,
                        interpolation=cv2.INTER_AREA,
                    )

                _, buf = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(stream_quality)]
                )
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n"
                )
        finally:
            state.camera_capture.release_consumer()

    return StreamingResponse(
        generate(), media_type="multipart/x-mixed-replace; boundary=frame"
    )
