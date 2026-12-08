// Renders web/public/icon-maskable-512.png from the artwork of public/favicon.svg (spec 045).
// A maskable icon is cut to whatever shape the platform uses; only the circle of 80 % of the
// width around the centre is safe. So: the background to the edges, and the mark scaled to
// fit that circle (its strokes reach 152 of 200 units from the centre at full size; at 0.78
// they stay within 119, the safe radius being 160).
//
//   node web/scripts/make-maskable-icon.mjs
//
// Uses the Playwright installed on the machine (not a dependency of the web app).
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// `require` finds a globally installed Playwright (NODE_PATH); `import` would not.
const { chromium } = createRequire(import.meta.url)("playwright");

const SIZE = 512;
const SCALE = 0.78;
const publicDir = join(dirname(fileURLToPath(import.meta.url)), "..", "public");
const source = readFileSync(join(publicDir, "favicon.svg"), "utf8");
const mark = source.match(/<g [^>]*>([\s\S]*)<\/g>/);
if (!mark) throw new Error("favicon.svg: no <g> with the mark");

const offset = 200 * (1 - SCALE);
const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 400" width="${SIZE}" height="${SIZE}">
<rect width="400" height="400" fill="#0f172a"/>
<g transform="translate(${offset},${offset}) scale(${SCALE})" fill="none" stroke-linecap="round" stroke-linejoin="round">${mark[1]}</g>
</svg>`;

const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: SIZE, height: SIZE }, deviceScaleFactor: 1 });
  await page.setContent(`<body style="margin:0">${svg}</body>`);
  await page.screenshot({ path: join(publicDir, "icon-maskable-512.png"), clip: { x: 0, y: 0, width: SIZE, height: SIZE } });
} finally {
  await browser.close();
}
console.log("wrote public/icon-maskable-512.png");
