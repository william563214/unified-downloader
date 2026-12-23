export type ThemeMode = "system" | "light" | "dark";
type Rgb = [number, number, number];

export function resolveTheme(mode: ThemeMode): "light" | "dark" {
  if (mode === "light" || mode === "dark") return mode;
  if (typeof window !== "undefined" && window.matchMedia) {
    return window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }
  return "light";
}

function luminance(color: Rgb): number {
  const [r, g, b] = color.map((v) => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

/** accents also colour links, so move them toward ink until they read on the page */
export function readableAccent(accent: Rgb, theme: "light" | "dark"): Rgb {
  const page: Rgb = theme === "dark" ? [42, 42, 42] : [245, 245, 245];
  const ink = theme === "dark" ? 255 : 0;
  let color = accent;
  for (let step = 1; contrast(color, page) < 4.6 && step <= 20; step += 1) {
    color = accent.map((v) => Math.round(v + ((ink - v) * step) / 20)) as Rgb;
  }
  return color;
}

const systemBlue: Rgb = [0, 122, 255];
let systemAccent: Rgb | null = null;

/** value of the `system_accent` command; null where the OS colour is unknown */
export function setSystemAccent(accent: Rgb | null): void {
  systemAccent = accent;
}

/** WebView2 exposes the Windows accent to CSS; WebKit always answers blue */
function cssAccent(): Rgb | null {
  const probe = document.createElement("i");
  probe.style.color = "AccentColor";
  if (!probe.style.color) return null;
  document.body.append(probe);
  const parts = getComputedStyle(probe).color.match(/[\d.]+/g)?.map(Number);
  probe.remove();
  return parts && parts.length >= 3 ? (parts.slice(0, 3) as Rgb) : null;
}

export function applyTheme(mode: ThemeMode): void {
  const resolved = resolveTheme(mode);
  const root = document.documentElement;
  root.dataset.theme = resolved;
  root.style.colorScheme = resolved;
  const accent = readableAccent(
    systemAccent ?? cssAccent() ?? systemBlue,
    resolved,
  );
  root.style.setProperty("--accent", `rgb(${accent.join(", ")})`);
}
