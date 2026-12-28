import { useRef, useState } from "react";
import { usePolling } from "../../hooks/usePolling";
import { hwUrl } from "@/lib/api";

interface CameraDevice {
  id: string;
  label: string;
  node: string;
}

interface CameraDevices {
  supported: boolean;
  devices: CameraDevice[];
  selected: string | null;
  active: string | null;
}

export function CameraDeviceSelector() {
  const [status, setStatus] = useState<CameraDevices | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const pending = useRef(false);
  usePolling(async (signal) => {
    if (pending.current) return;
    const response = await fetch(hwUrl("/camera/devices"), { signal });
    if (response.ok) {
      const next: CameraDevices = await response.json();
      if (!pending.current) setStatus(next);
    }
  }, 1500);

  const choose = async (id: string) => {
    pending.current = true;
    setSaving(true);
    setError("");
    try {
      const response = await fetch(hwUrl("/camera/devices"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: id || null }),
      });
      if (!response.ok) throw new Error("Camera unavailable. Select an attached device.");
      setStatus(await response.json());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change camera.");
    } finally {
      pending.current = false;
      setSaving(false);
    }
  };

  if (!status?.supported) return null;
  const active = status.devices.find((device) => device.id === status.active);
  const selected = status.devices.some((device) => device.id === status.selected) ? status.selected : "";
  return (
    <div style={{ marginBottom: 10 }}>
      <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 11 }}>
        Camera
        <select
          aria-label="USB camera"
          value={selected || ""}
          disabled={saving}
          onChange={(event) => void choose(event.target.value)}
          style={{ flex: 1, minWidth: 0, background: "var(--lm-surface)", color: "var(--lm-text)", border: "1px solid var(--lm-border)", borderRadius: 4, padding: "4px 8px" }}
        >
          <option value="">Auto · newest USB camera</option>
          {status.devices.map((device) => <option key={device.id} value={device.id}>{device.label} ({device.node.replace("/dev/", "")})</option>)}
        </select>
      </label>
      <div role="status" style={{ fontSize: 11, color: error ? "var(--lm-red)" : "var(--lm-text-muted)", marginTop: 4 }}>
        {error || (saving ? "Switching camera…" : active ? `Active: ${active.label} (${active.node.replace("/dev/", "")})` : "Waiting for a USB camera")}
      </div>
    </div>
  );
}
