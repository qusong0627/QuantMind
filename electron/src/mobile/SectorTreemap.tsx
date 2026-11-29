/** 板块热力矩形图谱（squarified treemap，纯 SVG，无第三方依赖）：
 *  面积=板块/个股市值规模，颜色=涨跌幅（红涨绿跌，深浅=幅度）。
 *  方块太小放不下字就不写字，保证 400+ 概念板块也能画出不糊的图。 */

import React from 'react';

export interface TreemapItem {
  name: string;
  value: number;
  pct: number;
  /** 下钻用的原始标识（个股带代码） */
  key?: string;
}

interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
  index: number;
}

/** squarified treemap：短边铺行，行内按面积比例切分；返回与输入同序的矩形。 */
function squarify(areas: number[], x: number, y: number, w: number, h: number): Rect[] {
  const out: Rect[] = [];
  const total = areas.reduce((s, a) => s + (a > 0 ? a : 0), 0);
  if (total <= 0 || w <= 0 || h <= 0) return out;
  const scale = (w * h) / total;
  const items = areas
    .map((a, index) => ({ a: (a > 0 ? a : 0) * scale, index }))
    .filter((d) => d.a > 0);
  let cx = x;
  let cy = y;
  let cw = w;
  let ch = h;
  let row: Array<{ a: number; index: number }> = [];

  const worst = (r: Array<{ a: number }>, side: number): number => {
    const s = r.reduce((t, d) => t + d.a, 0);
    if (s <= 0) return Number.POSITIVE_INFINITY;
    const mx = Math.max(...r.map((d) => d.a));
    const mn = Math.min(...r.map((d) => d.a));
    return Math.max((side * side * mx) / (s * s), (s * s) / (side * side * mn));
  };

  const flush = () => {
    if (!row.length) return;
    const s = row.reduce((t, d) => t + d.a, 0);
    if (cw >= ch) {
      // 竖条贴左
      const sw = s / ch;
      let yy = cy;
      for (const d of row) {
        const hh = d.a / sw;
        out.push({ x: cx, y: yy, w: sw, h: hh, index: d.index });
        yy += hh;
      }
      cx += sw;
      cw -= sw;
    } else {
      // 横条贴上
      const sh = s / cw;
      let xx = cx;
      for (const d of row) {
        const ww = d.a / sh;
        out.push({ x: xx, y: cy, w: ww, h: sh, index: d.index });
        xx += ww;
      }
      cy += sh;
      ch -= sh;
    }
    row = [];
  };

  let i = 0;
  while (i < items.length) {
    const side = Math.min(cw, ch);
    const next = items[i];
    if (!row.length || worst([...row, next], side) <= worst(row, side)) {
      row.push(next);
      i += 1;
    } else {
      flush();
    }
  }
  flush();
  return out;
}

/** 红涨绿跌的分档底色（|pct| 越大越深） */
const colorOf = (pct: number): string => {
  if (pct >= 5) return '#b91c1c';
  if (pct >= 2) return '#dc2626';
  if (pct >= 0.5) return '#ef4444';
  if (pct > 0) return '#fca5a5';
  if (pct === 0) return '#e2e8f0';
  if (pct > -0.5) return '#86efac';
  if (pct > -2) return '#4ade80';
  if (pct > -5) return '#22c55e';
  return '#15803d';
};

const textOk = (pct: number): boolean => Math.abs(pct) >= 2;

const shortName = (name: string, max: number): string => {
  const s = name.trim();
  const per = 2; // 中文按 2 个宽度估算
  const cap = Math.max(2, Math.floor(max / per));
  return s.length > cap ? `${s.slice(0, cap - 1)}…` : s;
};

export const SectorTreemap: React.FC<{
  items: TreemapItem[];
  height?: number;
  onSelect?: (name: string) => void;
}> = ({ items, height = 250, onSelect }) => {
  const boxRef = React.useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = React.useState(340);
  React.useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth || 340));
    ro.observe(el);
    setWidth(el.clientWidth || 340);
    return () => ro.disconnect();
  }, []);

  const rects = React.useMemo(
    () => squarify(items.map((i) => i.value), 0, 0, width, height),
    [items, width, height],
  );

  return (
    <div ref={boxRef}>
      <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label="板块热力矩形图谱">
        {rects.map((r) => {
          const it = items[r.index];
          if (!it) return null;
          const fill = colorOf(it.pct);
          const light = textOk(it.pct);
          const showText = r.w > 34 && r.h > 20;
          const showPct = r.w > 30 && r.h > 32;
          return (
            <g
              key={`${it.name}-${r.index}`}
              onClick={onSelect ? () => onSelect(it.name) : undefined}
              style={onSelect ? { cursor: 'pointer' } : undefined}
            >
              <rect
                x={r.x + 0.6}
                y={r.y + 0.6}
                width={Math.max(0, r.w - 1.2)}
                height={Math.max(0, r.h - 1.2)}
                rx={2}
                fill={fill}
                stroke="var(--m-card)"
                strokeWidth="0.8"
              />
              {showText ? (
                <text
                  x={r.x + r.w / 2}
                  y={r.y + r.h / 2 - (showPct ? 3 : -3)}
                  textAnchor="middle"
                  fontSize={r.w > 70 ? 10 : 8.5}
                  fontWeight="700"
                  fill={light ? '#fff' : '#334155'}
                >
                  {shortName(it.name, r.w - 6)}
                </text>
              ) : null}
              {showPct ? (
                <text
                  x={r.x + r.w / 2}
                  y={r.y + r.h / 2 + 9}
                  textAnchor="middle"
                  fontSize="8.5"
                  fontWeight="700"
                  fill={light ? 'rgba(255,255,255,0.9)' : '#475569'}
                >
                  {`${it.pct > 0 ? '+' : ''}${it.pct.toFixed(2)}%`}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>
    </div>
  );
};
