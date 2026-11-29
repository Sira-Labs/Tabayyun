import { useEffect, useRef } from "react";
import { previewPlotData, type PreviewResponse } from "../../corrections";
import { createPlot, type Plot, type PlotOptions } from "./uplot";

const NS_PER_S = 1e9;
const HEIGHT = 220;
const AXIS = "#64748b";
const GRID = "rgba(100, 116, 139, 0.15)";
// Before: slate, readable on light and dark. After: the series line's blue.
const BEFORE = "#64748b";
const AFTER = "#0284c7";
const MARK_FILL = "rgba(139, 92, 246, 0.14)";
const MARK_EDGE = "rgba(139, 92, 246, 0.9)";

type Props = { preview: PreviewResponse; label: string; unit: string | null };

/** The corrected window as a band over the full height. */
function drawWindow(u: Plot, window: PreviewResponse["window"]) {
  const { ctx, bbox } = u;
  const x0 = Math.max(bbox.left, u.valToPos(Number(window.from) / NS_PER_S, "x", true));
  const x1 = Math.min(bbox.left + bbox.width, u.valToPos(Number(window.to) / NS_PER_S, "x", true));
  if (x1 <= x0) return;
  ctx.save();
  ctx.fillStyle = MARK_FILL;
  ctx.fillRect(x0, bbox.top, x1 - x0, bbox.height);
  ctx.strokeStyle = MARK_EDGE;
  ctx.lineWidth = 1;
  ctx.setLineDash([5, 3]);
  ctx.strokeRect(x0, bbox.top + 1, x1 - x0, bbox.height - 2);
  ctx.restore();
}

/** What a correction would do: the curve before (grey) and after (blue) around its window,
 * the window as a band. The default export, so uPlot loads with it. */
export default function PreviewChart({ preview, label, unit }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const plot = useRef<Plot | null>(null);
  const latest = useRef(preview);

  useEffect(() => {
    latest.current = preview;
  });

  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const opts: PlotOptions = {
      width: Math.max(el.clientWidth, 280),
      height: HEIGHT,
      legend: { show: false },
      cursor: { drag: { x: false, y: false } },
      scales: {
        x: { time: true, range: () => [Number(latest.current.shown.from) / NS_PER_S, Number(latest.current.shown.to) / NS_PER_S] },
      },
      axes: [
        { stroke: AXIS, grid: { stroke: GRID } },
        { stroke: AXIS, grid: { stroke: GRID }, label: unit ?? undefined, size: 60 },
      ],
      series: [
        {},
        { label: "Before", stroke: BEFORE, width: 2, spanGaps: false, points: { show: false } },
        { label: "After", stroke: AFTER, width: 1.5, spanGaps: false, points: { size: 5 } },
      ],
      hooks: { drawClear: [(u) => drawWindow(u, latest.current.window)] },
    };
    const u = createPlot(opts, previewPlotData(latest.current), el);
    plot.current = u;
    const observer =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(() => u.setSize({ width: Math.max(el.clientWidth, 280), height: HEIGHT }));
    observer?.observe(el);
    return () => {
      observer?.disconnect();
      u.destroy();
      plot.current = null;
    };
    // Created once per mount; a later preview goes through setData.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    plot.current?.setData(previewPlotData(preview), true);
  }, [preview]);

  return (
    <div
      ref={host}
      role="img"
      aria-label={`Preview of ${label}: the curve before and after the correction. The table below holds the same ranges.`}
      className="w-full"
      data-testid="preview-chart"
    />
  );
}
