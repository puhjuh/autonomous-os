import { useEffect, useRef, useState, type CSSProperties } from "react";
import { S } from "./styles";

type MotorStatus = {
  kind: "status"; protocol: string; state: string; message: string;
  detail?: string; active: boolean; available: boolean; autoRequested: boolean;
  referenceState: string; benchBusy: boolean; liveBusy: boolean;
  releaseConfirmed: boolean | null;
};
type MotorAck = { kind: "ack"; action?: string; ok: boolean; error?: string };
const button: CSSProperties = { padding: "7px 14px", borderRadius: 6, border: "1px solid var(--lm-border)", background: "var(--lm-surface)", color: "var(--lm-text)", cursor: "pointer", fontWeight: 600 };

export function MotorTracking() {
  const socket = useRef<WebSocket | null>(null);
  const [status, setStatus] = useState<MotorStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let heartbeat: ReturnType<typeof setInterval> | undefined;
    function connect() {
      const url = new URL(window.location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      url.port = "8088"; url.pathname = "/api/v1/yaw-face/ws"; url.search = ""; url.hash = "";
      const ws = new WebSocket(url);
      socket.current = ws;
      ws.onopen = () => {
        if (cancelled) return;
        heartbeat = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ action: "heartbeat" }));
        }, 500);
      };
      ws.onmessage = (event) => {
        let packet: MotorStatus | MotorAck;
        try { packet = JSON.parse(String(event.data)); } catch { return; }
        if (packet.kind === "status" && packet.protocol === "lamp-yaw-face/v1") {
          setStatus(packet);
        } else if (packet.kind === "ack") {
          if (!packet.ok) setError(packet.error || "Motor command was rejected.");
          if (packet.action !== "requestAuto" || !packet.ok) setPending(false);
        }
      };
      ws.onclose = () => {
        if (heartbeat) clearInterval(heartbeat);
        if (socket.current === ws) socket.current = null;
        if (!cancelled) { setStatus(null); setPending(false); retry = setTimeout(connect, 2000); }
      };
      ws.onerror = () => ws.close();
    }
    connect();
    return () => {
      cancelled = true;
      if (retry) clearTimeout(retry);
      if (heartbeat) clearInterval(heartbeat);
      socket.current?.close(); socket.current = null;
    };
  }, []);

  const send = (action: "start" | "stop") => {
    const ws = socket.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    setError(null); setPending(true);
    if (action === "start") {
      if (!status?.autoRequested) ws.send(JSON.stringify({ action: "requestAuto" }));
      ws.send(JSON.stringify({ action, attending: true, powerUnchanged: true, cameraUnchanged: true }));
    } else ws.send(JSON.stringify({ action }));
  };
  const ready = !!status && status.available && status.referenceState === "current" && !status.benchBusy && !status.liveBusy;
  const active = !!status?.active;
  const detail = error || status?.detail;
  return (
    <section style={S.card} aria-label="Motor tracking">
      <div style={S.cardLabel}>Motor Tracking</div>
      <div role="status" style={{ margin: "8px 0", color: active ? "var(--lm-green)" : "var(--lm-text-dim)", fontSize: 12 }}>
        {status ? status.message : "Motor controller disconnected"}
      </div>
      {detail && <div role="alert" style={{ color: "var(--lm-red)", fontSize: 12, marginBottom: 8 }}>{detail}</div>}
      {status && status.referenceState !== "current" && <div style={{ fontSize: 11, marginBottom: 8 }}>Review the motor reference before starting. <a href={`${window.location.protocol}//${window.location.hostname}:8088/ui/yaw-face.html`}>Open motor reference</a></div>}
      <div style={{ display: "flex", gap: 8 }}>
        <button style={button} disabled={pending || !ready || active} onClick={() => send("start")}>Start</button>
        <button style={button} disabled={pending || !status || (!active && !status.autoRequested)} onClick={() => send("stop")}>Pause</button>
      </div>
      <div style={{ fontSize: 11, color: "var(--lm-text-muted)", marginTop: 8 }}>
        Pause releases motor 3. Start resumes face follow without a countdown. After motor power or its position reference changes, <a href={`${window.location.protocol}//${window.location.hostname}:8088/ui/yaw-face.html`}>review the marks</a> before starting.
      </div>
    </section>
  );
}
