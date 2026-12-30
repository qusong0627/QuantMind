/**
 * A 股热力数据语义配色（红涨绿跌）：
 * 仅用于行情数据色块，文字按底色亮度自动切换深/白以保障可读性。
 */

type RGB = [number, number, number];

const UP_STOPS: RGB[] = [
  [254, 226, 226], // red-100
  [248, 113, 113], // red-400
  [220, 38, 38],   // red-600
];

const DOWN_STOPS: RGB[] = [
  [209, 250, 229], // emerald-100
  [52, 211, 153],  // emerald-400
  [5, 150, 105],   // emerald-600
];

const FLAT_STOPS: RGB[] = [
  [241, 245, 249], // slate-100
  [203, 213, 225], // slate-300
];

const UP_DARK = '#7f1d1d';
const DOWN_DARK = '#064e3b';
const FLAT_DARK = '#475569';

const rampRgb = (stops: RGB[], t: number): RGB => {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(t) ? t : 0));
  const pos = clamped * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(pos));
  const f = pos - i;
  const a = stops[i];
  const b = stops[i + 1];
  return [
    Math.round(a[0] + (b[0] - a[0]) * f),
    Math.round(a[1] + (b[1] - a[1]) * f),
    Math.round(a[2] + (b[2] - a[2]) * f),
  ];
};

const css = ([r, g, b]: RGB) => `rgb(${r},${g},${b})`;
const channel = (v: number) => {
  const c = v / 255;
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
};
const luminance = ([r, g, b]: RGB) => 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
const onColor = (rgb: RGB, dark: string) => (luminance(rgb) < 0.28 ? '#ffffff' : dark);
const isFlat = (v: number) => !Number.isFinite(v) || Math.abs(v) < 0.005;

export const pctIntensity = (pct: number, scale = 3) =>
  Number.isFinite(pct) ? Math.min(Math.abs(pct) / scale, 1) : 0;

export const breadthIntensity = (ratio: number) =>
  Number.isFinite(ratio) ? Math.min(Math.abs(ratio - 0.5) * 2, 1) : 0;

const pctStops = (pct: number) => (isFlat(pct) ? FLAT_STOPS : pct > 0 ? UP_STOPS : DOWN_STOPS);
const breadthStops = (ratio: number) =>
  !Number.isFinite(ratio) || Math.abs(ratio - 0.5) < 0.01 ? FLAT_STOPS : ratio > 0.5 ? UP_STOPS : DOWN_STOPS;

export function pctColor(pct: number, scale = 3): string {
  return css(rampRgb(pctStops(pct), pctIntensity(pct, scale)));
}

export function breadthColor(ratio: number): string {
  return css(rampRgb(breadthStops(ratio), breadthIntensity(ratio)));
}

export const pctTextColor = (pct: number, scale = 3) => {
  const rgb = rampRgb(pctStops(pct), pctIntensity(pct, scale));
  return onColor(rgb, isFlat(pct) ? FLAT_DARK : pct > 0 ? UP_DARK : DOWN_DARK);
};

export const breadthTextColor = (ratio: number) => {
  const rgb = rampRgb(breadthStops(ratio), breadthIntensity(ratio));
  const flat = !Number.isFinite(ratio) || Math.abs(ratio - 0.5) < 0.01;
  return onColor(rgb, flat ? FLAT_DARK : ratio > 0.5 ? UP_DARK : DOWN_DARK);
};

export const pctTextClass = (pct: number) =>
  pct > 0 ? 'text-red-600' : pct < 0 ? 'text-emerald-600' : 'text-slate-500';
