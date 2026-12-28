# Camera Lifecycle — Reactive On/Off

Camera should be **reactive**: on when needed, off when idle. Saves CPU/RAM, respects privacy.

## Current State

- `POST /camera/disable` / `POST /camera/enable` — manual toggle from web monitor
- Camera feeds sensing: face recognition (ONNX InsightFace), pose/motion (ONNX), light level (pixel mean), presence (pixel diff)
- Voice pipeline (mic) runs independently of camera
- Sound perception runs independently of camera

## Design: Camera On/Off as the Only Switch

No new abstractions. Camera on = full sensing. Camera off = vision sensing stops, audio sensing continues.

### When camera is OFF

- `_tick()` skips all vision perceptions (face, pose, motion, light)
- Sound perception still runs (mic-based)
- Wake word detection still runs (voice_service)
- TTS still works
- Servo/LED still work
- Web monitor Camera tab shows "Disabled" with Enable button

### When camera is ON

- All perceptions run as normal
- Face/pose ONNX inference every other tick (existing optimization)

## Auto-Off Triggers

### 1. Scene: night

When `/scene` activates `night` → turn camera off.
- User going to sleep, no need for vision
- Sound perception stays for wake word / sound spike

### 2. Emotion: sleepy

When `/emotion` receives `sleepy` → turn camera off.
- Same as night, agent explicitly put lamp to sleep

### 3. Presence idle timeout

When presence state transitions to `away` (no motion for away_timeout seconds) → turn camera off.
- Nobody in the room, no point running vision
- Sound spike or wake word will turn it back on

### 4. Voice command: "don't look" / "stop watching"

User says "Lamp, đừng nhìn" / "don't watch me" / "privacy mode" → agent calls `[HW:/camera/disable:{}]`.
- Explicit user request for privacy
- Only voice command or web toggle can re-enable

### 5. Scene: focus, reading, movie

When `/scene` activates `focus`, `reading`, or `movie` → turn camera off.
- User already present and engaged, no need to keep detecting
- Presence is already known from the scene activation
- Saves CPU during long sessions
- Camera re-enables when scene changes or user leaves (detected by sound/wake word)

## Auto-On Triggers

### 1. Wake word detected

Voice service detects wake word ("Looney", etc.) → turn camera on.
- User is actively engaging, may need visual context
- Always works because mic runs independently

### 2. Sound spike (loud noise)

Sound perception detects RMS above threshold while camera is off → turn camera on.
- Someone may have entered the room
- Camera on → face detect → presence.enter if person found
- If no face detected after N seconds, camera off again (avoid false positive drain)

### 3. Scene change to active scene

When `/scene` changes from night/sleep to energize or relax → turn camera on.
- User or agent activated a daytime scene

### 4. Emotion change from sleepy to anything else

When `/emotion` receives non-sleepy emotion → turn camera on.
- Agent is actively interacting, may need vision

### 5. Morning cron / scheduled

Cron job at configured wake time (e.g. 6:00 AM) → turn camera on.
- Ready for morning routine before user says anything

### 6. Voice command: "look" / "nhìn xem"

User says "Lamp, nhìn xem" / "look at me" / "camera on" → agent calls `[HW:/camera/enable:{}]`.
- Explicit user request

### 7. Telegram/web chat with visual context needed

Agent needs snapshot (camera skill) → auto-enable camera, take snapshot, optionally leave on or disable after.

## Manual Override

Web monitor Camera tab toggle always works. Manual disable stays until:
- User manually re-enables
- OR a voice command explicitly re-enables

Manual override does NOT get auto-overridden by scene/emotion/presence triggers. Only explicit user action (voice command, web toggle) clears manual override.

## Implementation Plan

### HAL (Python)

1. **`server.py`**: ✅ Done — Already has `/camera/disable`, `/camera/enable`, `_camera_disabled` flag.

2. **`_camera_manual_override` flag**: ✅ Done — `/camera/disable` sets override, `/camera/enable` clears it. `_auto_camera_off()` / `_auto_camera_on()` helpers respect override.

3. **Scene endpoint** (`/scene`): ✅ Done — After setting scene:
   - `night`, `focus`, `reading`, `movie` → `_auto_camera_off("scene:{name}")`
   - `energize`, `relax` → `_auto_camera_on("scene:{name}")`

4. **Emotion endpoint** (`/emotion`): ✅ Done — preset "camera" field drives behavior:
   - `sleepy` has `"camera": "off"` → `_auto_camera_off("emotion:sleepy")`
   - Any non-off emotion when camera is auto-off → `_auto_camera_on("emotion:{name}")`

5. **Presence service**: ❌ Skipped — camera stays on when away. Turning off would break auto-greeting (face detect → presence.enter) when user returns. CPU cost not worth losing autonomous detection.

6. **Sound perception**: ❌ Skipped — camera off cases (scene/emotion/manual) all have explicit re-enable paths. Sound spike adds complexity (30s timer, face check) without covering new cases.

7. **`_tick()` in sensing_service**: ✅ Already works — `frame = None` when camera stopped, vision perceptions skip. No change needed.

### Lamp (Go)

8. **Voice service / wake word**: ❌ Skipped — wake word → agent → emotion preset `"camera": "on"` already re-enables camera automatically. No need for early enable.

9. **Healthwatch**: ✅ No change needed — camera state is independent of health monitoring.

### OpenClaw Skills

10. **Camera skill**: ✅ Done — voice/chat toggle + auto-enable before capture.

11. **Scene / Emotion SKILL.md**: ❌ Skipped — camera toggle is automatic in server.py via preset `"camera"` field. Agent doesn't need to know.

### Lamp Go (intent.go, lib/hal)

12. **intent.go + lib/hal/client.go**: ❌ Skipped — local intents call `/scene` endpoint which already handles camera via preset. No Go-side camera helpers needed.

### Web Monitor

13. ✅ Already done — Camera tab has Enable/Disable toggle.

## Skill Changes Needed

### Camera SKILL.md — ✅ Done

- ✅ Description updated with toggle trigger phrases
- ✅ Examples for disable/enable via `[HW:/camera/disable:{}]` and `[HW:/camera/enable:{}]`
- ✅ Auto-enable before capture rule added
- ✅ Rule: never toggle camera proactively without user request

### Servo-control SKILL.md

- No change needed — camera is separate from servo hold

### New consideration: agent should NOT call camera disable/enable proactively

- Only user-initiated voice commands or system triggers (scene, emotion, presence) should toggle
- Agent must never decide on its own to turn camera off/on without user asking

## Pi CSI Mounting Orientation

Monitor → Camera → **Camera Settings** offers mounting rotation and flips. `GET /api/hardware/camera/controls` reads the settings; `POST /api/hardware/camera/controls` updates them through the OS-server proxy to HAL `/camera/controls`.

- `rotation`: integer `0`, `90`, `180`, or `270`, clockwise; default `0`.
- `hflip` / `vflip`: strict JSON booleans, for left/right and top/bottom flips; both default `false`.

Example patch: `{"rotation": 90, "hflip": false, "vflip": false}`. The rpicam decode loop applies rotation first, then flips in the rotated axes, before digital zoom and shared `last_response`. Tracking, perception, snapshots, and the preview all consume corrected pixels. Quarter turns (90°/270°) swap delivered width and height. LCD orientation is separate.

Orientation persists with the other settings in `rpicam-controls.json`: `HAL_RPICAM_CONTROLS_PATH` overrides the path, otherwise `HAL_STATE_DIR/rpicam-controls.json` is used when configured, falling back to `${XDG_STATE_HOME:-~/.local/state}/lamp/rpicam-controls.json`. **Reset to Auto** (`{"reset": true}`) restores exposure, focus, and other automatic defaults including 30 fps and a 0-second autofocus pause, while retaining saved `rotation`, `hflip`, and `vflip`; an explicit patch can override those fields in the same request. Applying settings clears cached frames and requests a capture restart, without enabling a disabled camera.

## Pi CSI Autofocus Pause

Monitor → Camera → **Camera Settings** includes an **Autofocus pause** slider. It sets `autofocus_interval_s`, a persisted integer from `0` to `30` seconds (default `0`), through the same controls API and **Apply** button.

- With `autofocus_mode: "continuous"` and a pause of `0`, continuous autofocus remains active.
- With a positive pause in continuous mode, capture starts with one autofocus scan. After that scan completes, successfully or unsuccessfully, the lens holds for the selected number of seconds before another scan begins. Scans never overlap, and refocusing does not restart video.
- Manual and auto-on-start focus keep their existing behavior; the slider is disabled in those modes.
- A capture restart, including one caused by a consumer changing capture fps, starts a new initial scan. Applying settings can therefore refocus before the next pause.

The controls response advertises `autofocus_throttle_supported`. The paused-scan path uses the existing system-Python Picamera2 dependency to emit JPEG frames into the shared camera driver; orientation, zoom, preview, tracking, and perception keep consuming the same corrected frames. When this capability is unavailable, the slider is disabled and a positive `autofocus_interval_s` request is rejected before settings are persisted; no dependencies are installed automatically.

Use live observation to check whether less frequent autofocus reduces bounding-box movement. The control alone does not establish that autofocus caused the movement.

## Digital Zoom

Software zoom for focusing on small subjects (e.g. a laptop screen during a video call so Lamp can read it).

### API

- `POST /camera/zoom` body `{"zoom": <float>}` — sets zoom factor, range `1.0` (no zoom) to `5.0`. Returns updated `CameraInfoResponse`.
- `GET /camera` includes `zoom` field with current factor.

### How it works

Zoom is applied **inside the capture/decode loop** (`drivers/camera/video_capture_device.py::_video_capture_loop`, or the Pi CSI rpicam decode loop) after rotation and any mounting flips, before `last_response` is set. The loop center-crops the frame by `1/zoom` and resizes back to the oriented dimensions, so every downstream consumer reads the same zoomed buffer:

| Consumer | Source | Sees zoom? |
|---|---|---|
| `/camera/snapshot` (vision tool) | `camera_capture.last_frame` | ✅ |
| `/camera/stream` (web UI) | `camera_capture.last_frame` | ✅ |
| Sensing orchestrator (face recog, motion, pose, emotion) | `camera_capture.capture()` → `last_response` | ✅ |
| Tracker service | `camera_capture.last_frame` | ✅ |

### Trade-off

Zoom > 1 narrows the effective field of view for **every** consumer:

- ✅ Faces on a small surface (laptop screen) become large enough for InsightFace to detect → presence.enter can trigger from a video-call participant.
- ✅ Vision tool snapshot reads on-screen content clearly.
- ❌ People/objects outside the center crop are invisible to face recog / motion / pose / tracker.
- ❌ Active tracking can lose target if it moves outside the cropped region.

Treat zoom > 1 as a **temporary mode** for a specific subject. Reset to `1.0` (web UI Reset button or `POST /camera/zoom {"zoom": 1.0}`) when finished to restore wide sensing.

### Storage

Zoom state lives on the device instance (`LocalVideoCaptureDevice.zoom`). Not persisted — resets to `1.0` on server restart. No auto-reset on camera disable/enable.

### Web UI

Monitor → Camera tab → Live Stream card has a Zoom slider (1.0×–5.0×, step 0.1, debounced 200 ms POST) with a Reset button. Slider value shows amber when zoomed to warn about narrowed FOV.

## Exposure & Frame Rate

The USB camera's auto-exposure stretches integration time in low light (~60ms), capping delivery at **~16fps at every resolution** — this is the exposure clock, not USB bandwidth (720p and 4K both cap at 16fps). Pinning **manual** exposure avoids that throttle, but manual with high gain drives the camera ISP into an unstable state that corrupts colors (green/magenta posterized frames) and sticks for the whole capture session — observed on multiple devices with gain 255 and gain 192. HAL therefore defaults to **auto** exposure; switch to manual only when a stable frame rate matters more than adaptive brightness, and keep gain ≤ ~144.

### Config (env, read by `config.py`)

| Var | Default | Meaning |
|---|---|---|
| `HAL_CAMERA_AUTO_EXPOSURE` | `auto` | `auto` uses the camera's adaptive auto-exposure (default; brighter/adaptive but throttles fps in low light). `manual` pins exposure using the values below — risks the ISP color corruption with high gain. |
| `HAL_CAMERA_EXPOSURE` | `330` | Manual exposure time, V4L2 `exposure_absolute` ×100µs: `200`=20ms (30fps), `330`=33ms (≈30fps ceiling), `500`=50ms (≈20fps). |
| `HAL_CAMERA_GAIN` | `96` | Sensor gain (camera-specific, e.g. 0–255). Brightens without costing fps, but adds noise; values above ~144 risk the ISP color corruption. |
| `HAL_CAMERA_BRIGHTNESS` | _(unset)_ | Brightness offset (camera-specific, e.g. -64..64). Digital lift. |

The defaults apply even with no `.env` entries. To pin the frame rate on a device, set `HAL_CAMERA_AUTO_EXPOSURE=manual` per device — the manual fallbacks (330 / 96) are values verified color-stable; the old defaults (`manual` / 500 / 255) are the known-toxic combo.

### How it works

`_apply_camera_controls()` (`drivers/camera/video_capture_device.py`) runs after the resolution is set on open **and on every device reopen** — a fresh open resets the camera to defaults, which would otherwise silently drop manual exposure and re-introduce the FPS throttle. It maps to V4L2/UVC controls via OpenCV: `CAP_PROP_AUTO_EXPOSURE` (1=manual, 3=auto), `CAP_PROP_EXPOSURE`, `CAP_PROP_GAIN`, `CAP_PROP_BRIGHTNESS`.

In `auto` mode the control is actively set to 3 (aperture-priority) on every open, not left untouched: UVC cameras retain manual exposure/gain across HAL restarts, so a leftover manual state from an earlier configuration would otherwise survive an `.env` switch to `auto`. Leftover manual **gain** is not reset (its default is camera-specific and auto-exposure compensates); clear it once with `v4l2-ctl -d /dev/video0 --set-ctrl gain=<default>` if colors stay off after switching to auto. Note `.env` changes only take effect after `systemctl restart hal` — the running process keeps the env it started with.

### Trade-off

Frame rate vs brightness is a hard physical trade-off in a dark room: the max exposure that still holds 30fps is ~33ms (`HAL_CAMERA_EXPOSURE=330`); a brighter image needs a longer exposure (fewer fps) or more gain (noisier). The stream endpoint is separately capped at `HAL_CAMERA_STREAM_FPS` (default 10), so the monitor's live view does not reflect the capture rate.

## Device Selection

By default the camera is opened by index: `HAL_CAMERA_INDEX` (default `0`) → `/dev/video0`, with a fallback scan (`/dev/cam` udev symlink, then indexes 0–5). A bare index is fragile — plugging another USB device or a changed boot enumeration order can shuffle `/dev/video<N>`.

`HAL_CAMERA_NAME` (optional) selects the camera by hardware name instead, mirroring how audio devices are picked (`resolve_camera_device_id()` in `drivers/camera/video_capture_device.py`). It is a case-insensitive substring of the v4l2 device name (e.g. `OPENAICAM`). Resolution order:

1. **`/dev/v4l/by-id` capture symlink** (`...-video-index0`) whose name contains the needle — returned as the symlink path, so reopens keep following it even when the kernel renumbers `/dev/video<N>` after a replug or USB power-cycle.
2. **sysfs name scan** — `/sys/class/video4linux/video<N>/name` match (lowest N first), skipping UVC metadata sibling nodes (same name, non-zero `index` attribute, cannot capture).
3. **Legacy index fallback** with a warning when nothing matches (camera absent or renamed).

Unset `HAL_CAMERA_NAME` keeps the exact legacy index behavior.

## Failure Recovery

The capture loop (`drivers/camera/video_capture_device.py`) recovers from two distinct device failures, both by releasing and reopening the V4L2 device via `_reopen_with_backoff()` (retry with exponential backoff 1s→30s, never permanently exits the loop while HAL runs; MJPEG, resolution and exposure are re-applied on every reopen):

- **`read()` failure** — USB autosuspend or a transient V4L2 error makes `read()` return `ret=False`. One 1s retry, then reopen.
- **USB runtime power management** — when HAL opens a USB camera, it resolves that camera's own sysfs device dynamically and writes `power/control=on`, so the kernel does not autosuspend it during an idle capture interval. The setting is repeated after HAL starts and after a watchdog USB rebind. CSI/non-USB cameras, kernels without that control, and permission failures are skipped without interrupting capture. This prevents a known source of UVC resume/ISP wedges; the color watchdog remains the fallback for firmware faults that occur for another reason.
- **ISP freeze** — the camera keeps delivering the **same buffer** with `ret=True` (seen on the UVC cam with manual exposure/gain), so the `read()`-failure path never fires while every consumer (realtime look, sensing, tracking, snapshot) silently works on a stale scene. A watchdog compares a subsampled signature of each frame; byte-identical frames for 10s (`_FREEZE_REOPEN_S`) cannot come from a live sensor and trigger a reopen. Log line: `Camera frozen — identical frames for Ns, reopening device`.
- **ISP color corruption** — the same wedged ISP can instead keep delivering **changing** frames whose chroma is garbage: posterized green+magenta, red+magenta, or a broad magenta/deep-magenta palette, with every v4l2 control correct (seen live on the SunplusIT cam right after a close/open cycle). The freeze watchdog cannot see this, so a second watchdog checks the subsampled frame in HSV (throttled to ~1 check/s): a frame is corrupt when either (a) extreme-saturation green covers ≥10% (`_COLOR_GREEN_FRAC`) **and** magenta ≥0.8% (`_COLOR_MAGENTA_FRAC`), (b) red ≥15% (`_COLOR_RED_FRAC`) **and** magenta ≥1% (`_COLOR_RED_MAGENTA_FRAC`), or (c) broad magenta ≥15% (`_COLOR_MAGENTA_DOMINANT_FRAC`) **and** deep magenta (HSV hue 155–169) ≥10% (`_COLOR_DEEP_MAGENTA_FRAC`), at saturation ≥100 (`_COLOR_SAT_MIN`, value ≥60). The companion hue requirements keep a legitimate single-hue red or pink LED spill from triggering recovery. Corruption must be uninterrupted for 12s (`_COLOR_CORRUPT_REOPEN_S`; one clean frame resets) before triggering the same recovery as a freeze. Thresholds were calibrated from live corrupt captures: green 0.19 / magenta 0.012, red 0.23–0.42 / magenta 0.10–0.35, the first stream failure red 0.258 / magenta 0.016, and the blue-LED specimen magenta 0.24 / deep-magenta 0.16. Log line: `Camera color corruption — posterized green/magenta frames for Ns, reopening device`.

### ISP deep-stuck → USB power-cycle escalation

Sometimes the ISP wedges **deeper** than a V4L2 reopen can fix: frames come back posterized green/pink or freeze again right after the reopen, even though every v4l2 control is correct (auto_exposure=3, sane gain). Observed on the SunplusIT UVC cam (`1bcf:28cc`); the only verified fix short of a reboot is power-cycling the USB port.

Both ISP watchdogs (freeze and color corruption) share one escalation ladder via `_recover_isp_fault()`:

- **Trigger** — the **first** ISP fault (`_ISP_FAULT_ESCALATE_COUNT` = 1) escalates immediately. A plain V4L2 reopen does **not** reset the ISP — device-verified, reopening a wedged ISP re-triggers the exact green/posterized glitch, so the watchdog fires again seconds later and the loop hammers itself into a self-perpetuating churn. Going straight to a power-cycle avoids that; the 10-minute cooldown below (not a fault count) is what bounds how often an actually-dead camera gets cycled. `read()`-failure reopens do **not** count (those a plain reopen does fix). Faults are still tracked over a sliding window (`_ISP_FAULT_WINDOW_S`, 600s) for the cooldown accounting.
- **USB path resolution** — dynamic, never hardcoded: walk up the sysfs parent chain from `/sys/class/video4linux/video<N>/device` until the node carrying `idVendor` (the USB device), take its basename (e.g. `1-1`). If the camera is not USB-backed (e.g. a CSI sensor), escalation is skipped with a log line and the plain reopen path is kept.
- **Power-cycle** — write the bus path to `/sys/bus/usb/drivers/usb/unbind`, wait ~3s (`_USB_REBIND_DELAY_S`), write it to `.../bind` (HAL runs as root), then wait up to 15s (`_USB_DEVNODE_TIMEOUT_S`) for `/dev/video<N>` to re-enumerate. **Once the node reappears, settle a further 5s (`_USB_SETTLE_AFTER_BIND_S`) before handing control back to `_reopen_with_backoff()`** — the node can reappear in <1s but the ISP firmware is still booting, and reopening mid-boot brings the frame back corrupt again; device-verified, a power-cycle + immediate reopen comes back green, the same cycle with the settle comes back clean. Best-effort: any sysfs failure logs and falls back to the plain reopen.
- **Cooldown** — at most one power-cycle per 10 minutes (`_USB_POWER_CYCLE_COOLDOWN_S`); a physically dead camera must not loop unbind/bind forever. While in cooldown, faults keep taking the plain reopen path.
- **Log line** — `Camera USB power-cycle (ISP fault — plain reopen won't clear an ISP wedge; N fault(s) in Ws)`, then `Camera USB power-cycled (1-1) — /dev/video0 is back, settling 5s`.

## Edge Cases

- **Guard mode + camera off**: ✅ Done — guard SKILL.md step 1: `[HW:/camera/enable:{}]` before enabling guard. Overrides manual disable.
- **Face enroll while camera off**: `/face/enroll` uses uploaded image, not live camera. No conflict.
- **Snapshot request while camera off**: Return 503 with message "Camera disabled". Agent handles gracefully.
- **Multiple rapid triggers**: Debounce camera start/stop — don't restart if already starting. `camera_capture.start()` already handles "already started" case.
- **Sound spike false positive loop**: After sound spike auto-on, if no face detected within 30s → auto-off again. Prevents camera staying on from random noise.


### Head USB camera startup — 2026-10-26

PJ identifies the installed camera as Arducam STARVIS 2, ASIN B0H3JS97RS. The Pi enumerates it as Sonix/Microdia 0c45:6360, serial SN0001, behind a Terminus 1a40:0101 hub at 480 Mbps. USB 3 connector shape does not establish SuperSpeed operation.

The installed private `~/.config/lamp/hal.env` uses `HAL_SIM_CAMERA_DRIVER=host` and `HAL_CAMERA_DEVICE=/dev/v4l/by-id/usb-Sonix_Technology_Co.__Ltd._USB_2.0_Camera_SN0001-video-index0`, with 1280×720 capture. `lamp-boot.sh` waits up to 30 seconds for this identity, exports its basename as `HAL_CAMERA_NAME`, and exits on absence so the existing systemd failure policy retries after 5 seconds. CSI selection and installations without an explicit device retain their existing startup behavior. The enabled `lamp-stack.target` and user lingering start HAL without login. Manual camera-disable state remains respected.

Linux host capture requests MJPEG after resolution selection, then 30 fps (or an explicit device FPS), on initial open and recovery. Raw YUYV previously negotiated 10 fps at 720p. macOS negotiation is unchanged. Service restart and live images were checked; a complete Pi power-cycle is still untested. Physical motor control remains off. Evidence: `/Users/peej/Documents/Projects/lamp/staging/usb-camera-2026-10-26/`.


### Lamp USB camera A/B testing

On the Pi's Linux host camera backend, USB discovery uses V4L2 capture-node symlinks (by-id first, by-path as fallback), ignoring metadata and platform codec nodes. Auto mode selects the most recently attached usable USB camera; selecting a camera explicitly keeps it selected until disconnected. A failed open/read is temporarily skipped and rediscovered on retry. Disconnecting clears the stale frame and the driver waits for an available camera without restarting HAL or switching to a virtual image. Orientation and zoom remain shared across all views. Different lenses may require new distance calibration; turn physical motor tracking off before swapping cameras.

`GET /camera/devices` reports `supported`, `devices` (id, label, node), `selected` (null for Auto), and `active` (null until a fresh frame arrives). `POST /camera/devices` accepts {"id": null} or the ID of an attached camera. The OS Camera monitor and Motor dashboard use this same HAL selection. Selection is scoped to the running HAL process; Auto is the startup default.
