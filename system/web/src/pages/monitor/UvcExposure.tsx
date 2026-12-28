import { useState } from "react";
import { usePolling } from "../../hooks/usePolling";
import { HW } from "./types";
import { S } from "./styles";

type Exposure = { supported: boolean; mode: "auto" | "manual"; value: number; min: number; max: number; step: number; unit_us: number };

export function UvcExposure() {
  const [exposure, setExposure] = useState<Exposure | null>(null);
  const [draft, setDraft] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  usePolling(async (signal) => {
    try {
      const response = await fetch(`${HW}/camera/uvc-exposure`, { signal });
      if (!response.ok) throw new Error("Could not read camera exposure.");
      setExposure(await response.json());
      setError(null);
    } catch (err) {
      if (!signal.aborted) setError(err instanceof Error ? err.message : "Could not read camera exposure.");
    }
  }, 3000);
  if (!exposure?.supported) return null;
  const value = draft ?? exposure.value;
  const range = Math.log(exposure.max / exposure.min);
  const slider = range > 0 ? Math.round(1000 * Math.log(value / exposure.min) / range) : 0;
  const change = (position: number) => {
    const raw = exposure.min * Math.exp(range * position / 1000);
    const snapped = exposure.min + Math.round((raw - exposure.min) / exposure.step) * exposure.step;
    setDraft(Math.min(exposure.max, Math.max(exposure.min, snapped)));
  };
  const apply = async (mode: "auto" | "manual") => {
    setBusy(true); setError(null);
    try {
      const response = await fetch(`${HW}/camera/uvc-exposure`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(mode === "manual" ? { mode, value } : { mode }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Could not change camera exposure.");
      setExposure(result); setDraft(null);
    } catch (err) { setError(err instanceof Error ? err.message : "Could not change camera exposure."); }
    finally { setBusy(false); }
  };
  return (
    <section style={S.card} aria-label="Camera exposure">
      <div style={S.cardLabel}>Camera Exposure</div>
      <label style={{ display: "grid", gap: 6, marginTop: 10, fontSize: 12, color: "var(--lm-text-dim)" }}>
        Exposure · darker / brighter
        <input type="range" min={0} max={1000} step={1} value={slider} disabled={busy}
          aria-valuetext={`${(value * exposure.unit_us / 1000).toFixed(1)} milliseconds`}
          onChange={(event) => change(Number(event.target.value))} />
      </label>
      <div style={{ fontSize: 11, color: "var(--lm-text-muted)", marginTop: 5 }}>
        {draft === null && exposure.mode === "auto" ? "Auto · manual starting value " : ""}
        {(value * exposure.unit_us / 1000).toFixed(1)} ms{draft !== null ? " · not applied" : exposure.mode === "manual" ? " · manual" : ""}. Shorter exposures darken the feed.
      </div>
      <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
        <button disabled={busy || draft === null} onClick={() => void apply("manual")}>Apply</button>
        <button disabled={busy || (draft === null && exposure.mode === "auto")} onClick={() => void apply("auto")}>Auto</button>
      </div>
      {error && <p role="alert" style={{ fontSize: 12, color: "var(--lm-red)" }}>{error}</p>}
    </section>
  );
}
