import { useRef, useState, type CSSProperties } from "react";
import { usePolling } from "../../hooks/usePolling";
import { S } from "./styles";
import { HW } from "./types";

type Settings = { easing: "off" | "exponential" | "smooth_damp"; smoothing_time_s: number; jump_debounce_s: number };
type Controls = { supported: boolean; settings: Settings; defaults: Settings; face_detection_confidence: number };
const inputStyle: CSSProperties = { width: "100%", padding: "7px 9px", borderRadius: 6, background: "var(--lm-surface)", color: "var(--lm-text)", border: "1px solid var(--lm-border)", fontSize: 12 };
const buttonStyle: CSSProperties = { ...inputStyle, width: "auto", cursor: "pointer" };

async function readControls(response: Response): Promise<Controls> {
  const result = await response.json();
  if (!response.ok) {
    throw new Error(typeof result.detail === "string" ? result.detail : "Could not update tracking smoothing.");
  }
  return result;
}

export function TrackingControls() {
  const [controls, setControls] = useState<Controls | null>(null);
  const [draft, setDraft] = useState<Partial<Settings>>({});
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const saving = useRef(false);
  const version = useRef(0);

  usePolling(async (signal) => {
    if (saving.current) return;
    const requestVersion = version.current;
    try {
      const result = await readControls(await fetch(`${HW}/servo/track/controls`, { signal }));
      if (requestVersion !== version.current) return;
      setControls(result);
      setLoadError(null);
    } catch (error) {
      if (requestVersion === version.current) setLoadError(error instanceof Error ? error.message : "Could not load tracking smoothing.");
    }
  }, 3000);

  const apply = async (reset = false) => {
    if (!controls || saving.current) return;
    saving.current = true;
    version.current += 1;
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      const result = await readControls(await fetch(`${HW}/servo/track/controls`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(reset ? { reset: true } : draft),
      }));
      setControls(result);
      setDraft({});
      setLoadError(null);
      setNotice(reset ? "Smoothing defaults restored." : "Tracking smoothing applied.");
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Could not apply tracking smoothing.");
    } finally {
      saving.current = false;
      setBusy(false);
    }
  };

  if (controls?.supported === false) return null;
  const settings = controls ? { ...controls.settings, ...draft } : null;
  const dirty = Object.keys(draft).length > 0;
  const change = (patch: Partial<Settings>) => { setDraft((current) => ({ ...current, ...patch })); setNotice(null); };
  return (
    <section style={S.card} aria-label="Tracking smoothing">
      <div style={S.cardLabel}>Tracking Smoothing</div>
      {loadError && <p role="alert" style={{ color: "var(--lm-red)", fontSize: 12 }}>{loadError}</p>}
      {!settings || !controls ? <p style={{ fontSize: 12 }}>Loading tracking smoothing…</p> : (
        <form onSubmit={(event) => { event.preventDefault(); void apply(); }}>
          <p style={{ color: "var(--lm-text-muted)", fontSize: 12, lineHeight: 1.6 }}>
            Ease the box and green target center to reduce jitter. The white cross marks the image center.
            Longer smoothing takes longer to follow real movement. Apply updates tracking immediately.
          </p>
          <p style={{ color: "var(--lm-text-dim)", fontSize: 12 }}>
            Minimum face detection confidence: {controls.face_detection_confidence.toFixed(2)}
          </p>
          <fieldset disabled={busy} style={{ border: 0, padding: 0, margin: 0 }}>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 14 }}>
              <label style={{ display: "grid", gap: 5, fontSize: 12, color: "var(--lm-text-dim)" }}>
                Easing type
                <select style={inputStyle} value={settings.easing} onChange={(event) => change({ easing: event.target.value as Settings["easing"] })}>
                  <option value="exponential">Ease out</option>
                  <option value="smooth_damp">Smooth damp</option>
                  <option value="off">Off</option>
                </select>
                <span style={{ fontSize: 11, color: "var(--lm-text-muted)" }}>
                  {settings.easing === "exponential" ? "Respond quickly, then ease into place." : settings.easing === "smooth_damp" ? "Accelerate gently, then settle without overshooting." : "Follow accepted positions immediately."}
                </span>
              </label>
              <label style={{ display: "grid", gap: 5, fontSize: 12, color: "var(--lm-text-dim)" }}>
                Smoothing time · {settings.smoothing_time_s.toFixed(2)} s
                <input type="range" min={0} max={2} step={0.05} value={settings.smoothing_time_s} disabled={settings.easing === "off"} aria-valuetext={`${settings.smoothing_time_s.toFixed(2)} seconds`} style={{ width: "100%", accentColor: "var(--lm-green)" }} onChange={(event) => change({ smoothing_time_s: Number(event.target.value) })} />
                <span style={{ fontSize: 11, color: "var(--lm-text-muted)" }}>Approximate time to settle 95% of a change. 0 removes easing.</span>
              </label>
              <label style={{ display: "grid", gap: 5, fontSize: 12, color: "var(--lm-text-dim)" }}>
                Jump confirmation · {settings.jump_debounce_s.toFixed(3)} s
                <input type="range" min={0} max={0.5} step={0.025} value={settings.jump_debounce_s} aria-valuetext={`${settings.jump_debounce_s.toFixed(3)} seconds`} style={{ width: "100%", accentColor: "var(--lm-green)" }} onChange={(event) => change({ jump_debounce_s: Number(event.target.value) })} />
                <span style={{ fontSize: 11, color: "var(--lm-text-muted)" }}>Hold sudden large jumps until they persist. 0 accepts them immediately.</span>
              </label>
            </div>
            <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap", marginTop: 16 }}>
              <button type="submit" disabled={!dirty} style={{ ...buttonStyle, opacity: dirty ? 1 : 0.5 }}>Apply</button>
              <button type="button" style={buttonStyle} onClick={() => void apply(true)}>Reset smoothing</button>
              <span style={{ fontSize: 12, color: "var(--lm-text-muted)" }}>{busy ? "Applying…" : dirty ? "Unsaved changes" : ""}</span>
            </div>
          </fieldset>
          {actionError && <p role="alert" style={{ color: "var(--lm-red)", fontSize: 12 }}>{actionError}</p>}
          {notice && <p role="status" style={{ color: "var(--lm-green)", fontSize: 12 }}>{notice}</p>}
        </form>
      )}
    </section>
  );
}
