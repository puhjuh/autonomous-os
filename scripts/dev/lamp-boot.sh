#!/usr/bin/env bash
# Boot the installed Pi stack without builds, downloads, or credential changes.
set -Eeuo pipefail
export PATH="/home/pj/.nvm/versions/node/v24.20.0/bin:/home/pj/.local/bin:/usr/local/bin:/usr/bin:/bin"
OS_REPO=/home/pj/Documents/lamp/autonomous-os
STATE=/home/pj/.local/state/lamp/autonomous-os
wait_for() {
  local url="$1"
  for ((i=0;i<120;i++)); do
    curl --max-time 2 --silent --fail --output /dev/null "$url" && return 0
    sleep 1
  done
  echo "Service did not become ready: $url" >&2
  return 1
}
case "${1:-start}" in
  run)
    component="${2:?component required}"
    [[ ! -f "/home/pj/.config/lamp/$component.env" ]] || source "/home/pj/.config/lamp/$component.env"
    case "$component" in
      hal)
        # CSI cameras are selected by libcamera, not a /dev/video index.
        # A missing USB camera must not prevent HAL voice/audio from starting.
        if [[ "${HAL_SIM_CAMERA_DRIVER:-host}" != "rpicam" && ( -n "${HAL_CAMERA_DEVICE:-}" || -z "${HAL_CAMERA_NAME:-}" ) ]]; then
          startup_camera="$(/usr/bin/python3 "$HOME/.local/share/lamp-startup/select_camera.py" "${HAL_CAMERA_DEVICE:-}")"
          if [[ -n "$startup_camera" ]]; then
            export HAL_CAMERA_NAME="$startup_camera"
            startup_video_node="$(readlink -f "$startup_camera")"
            if [[ "$startup_video_node" =~ /video([0-9]+)$ ]]; then export HAL_CAMERA_INDEX="${BASH_REMATCH[1]}"; fi
          elif [[ -n "${HAL_CAMERA_DEVICE:-}" ]]; then
            # Keep explicit missing hardware distinct from an unrelated /dev/video0.
            export HAL_CAMERA_NAME="$HAL_CAMERA_DEVICE" HAL_CAMERA_INDEX=9999
            echo "No unique USB camera for $HAL_CAMERA_DEVICE; starting remaining HAL services" >&2
          fi
        fi
        # Keep the USB capture object alive even when no camera is attached.
        if [[ "${HAL_SIM_CAMERA_DRIVER:-host}" == "host" ]]; then export HAL_USB_CAMERA_AUTO=1; fi
        cd "$OS_REPO/hal"
        exec .venv/bin/uvicorn hal.server:app --host 0.0.0.0 --port 5001
        ;;
      agent) cd "$OS_REPO"; exec "$STATE/os-server" claudecode-gatewayd ;;
      os) wait_for http://127.0.0.1:5001/docs; cd "$STATE"; exec ./os-server ;;
      web) wait_for http://127.0.0.1:5000/api/health/live; cd "$OS_REPO/system/web"; export LAMP_PROXY=http://127.0.0.1:5000; exec npm run dev -- --host 0.0.0.0 --strictPort ;;
      *) echo "Unknown component: $component" >&2; exit 2 ;;
    esac
    ;;
  start|stop|restart) systemctl --user "$1" lamp-stack.target ;;
  status) systemctl --user --no-pager status lamp-stack.target 'lamp-component@*.service' ;;
  logs) journalctl --user-unit='lamp-component@*' -n 100 --no-pager ;;
  *) echo 'Usage: lamp-boot.sh [start|stop|restart|status|logs]' >&2; exit 2 ;;
esac
