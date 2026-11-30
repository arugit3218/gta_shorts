/** Mark logos or watermarks already in the video, so they're taken out before rendering. */
import { useRef, useState } from "react";
import type { EraseBox } from "../types";
import { Icon } from "./Icon";

const MIN = 0.012;
export const MAX_BOXES = 8;

export const fmtAt = (t: number) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;

/** Boxes drawn over a video or a still frame. Fills its parent, which must be exactly the picture's size.
 * ``drawing`` false lets clicks through to what's underneath (the video's own controls). */
export function BoxCanvas({ boxes, onChange, drawing }: { boxes: EraseBox[]; onChange: (b: EraseBox[]) => void; drawing: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  const [draft, setDraft] = useState<EraseBox | null>(null);
  const pos = (e: { clientX: number; clientY: number }) => {
    const r = ref.current!.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))] as const;
  };
  const down = (e: React.PointerEvent) => {
    if (!drawing) return;
    e.preventDefault();
    const [px, py] = pos(e);
    // dragging inside a box moves it; anywhere else draws a new one
    const hit = boxes.findIndex((b) => px >= b.x && px <= b.x + b.w && py >= b.y && py <= b.y + b.h);
    const start = hit >= 0 ? boxes[hit] : null;
    let made: EraseBox | null = null;
    const move = (ev: PointerEvent) => {
      const [qx, qy] = pos(ev);
      if (start) {
        const x = Math.min(Math.max(0, start.x + qx - px), 1 - start.w);
        const y = Math.min(Math.max(0, start.y + qy - py), 1 - start.h);
        onChange(boxes.map((b, i) => (i === hit ? { ...b, x, y } : b)));
      } else {
        made = { x: Math.min(px, qx), y: Math.min(py, qy), w: Math.abs(qx - px), h: Math.abs(qy - py), mode: "fill", t0: null, t1: null };
        setDraft(made);
      }
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
      setDraft(null);
      if (made && made.w > MIN && made.h > MIN && boxes.length < MAX_BOXES) onChange([...boxes, made]);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
  };
  return (
    <div ref={ref} onPointerDown={down} className={`erase-canvas ${drawing ? "drawing" : ""}`}>
      {[...boxes, ...(draft ? [draft] : [])].map((b, i) => (
        <div key={i} className={`erase-box ${b.mode}`} style={{ left: `${b.x * 100}%`, top: `${b.y * 100}%`, width: `${b.w * 100}%`, height: `${b.h * 100}%` }}>
          <span>{i + 1}</span>
        </div>
      ))}
    </div>
  );
}

/** One row per box: how it's removed, when, and delete. ``now`` (the playhead) enables the time limits. */
export function BoxList({ boxes, onChange, now }: { boxes: EraseBox[]; onChange: (b: EraseBox[]) => void; now?: () => number }) {
  const upd = (i: number, patch: Partial<EraseBox>) => onChange(boxes.map((b, k) => (k === i ? { ...b, ...patch } : b)));
  if (!boxes.length) return null;
  return (
    <div className="stack sm">
      {boxes.map((b, i) => (
        <div key={i} className="row wrap erase-row">
          <strong className="small">Logo {i + 1}</strong>
          <div className="seg">
            <button type="button" className={b.mode === "fill" ? "active" : ""} onClick={() => upd(i, { mode: "fill" })} title="Rebuild the area from the picture around it">
              Erase
            </button>
            <button type="button" className={b.mode === "blur" ? "active" : ""} onClick={() => upd(i, { mode: "blur" })} title="Blur the area">
              Blur
            </button>
          </div>
          {now && (
            <>
              <button type="button" className="btn ghost sm" onClick={() => {
                  const t = Math.round(now() * 10) / 10;
                  upd(i, b.t1 != null && t > b.t1 ? { t0: t, t1: null } : { t0: t });
                }} title="Remove it only from the current moment on">
                {b.t0 == null ? "From here" : `From ${fmtAt(b.t0)}`}
              </button>
              <button type="button" className="btn ghost sm" onClick={() => {
                  const t = Math.round(now() * 10) / 10;
                  upd(i, b.t0 != null && t < b.t0 ? { t0: null, t1: t } : { t1: t });
                }} title="Remove it only up to the current moment">
                {b.t1 == null ? "Until here" : `Until ${fmtAt(b.t1)}`}
              </button>
              {(b.t0 != null || b.t1 != null) && (
                <button type="button" className="link-btn small" onClick={() => upd(i, { t0: null, t1: null })}>
                  Whole clip
                </button>
              )}
            </>
          )}
          <button type="button" className="btn ghost sm icon" onClick={() => onChange(boxes.filter((_, k) => k !== i))} aria-label={`Keep logo ${i + 1}`} title="Delete this box">
            <Icon name="trash" />
          </button>
        </div>
      ))}
    </div>
  );
}
