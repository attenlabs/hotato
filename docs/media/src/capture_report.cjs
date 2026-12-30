// Captures the frames for docs/media/hotato-report-drawer.gif from the report
// `hotato check --demo` writes, in the report's dark theme: the page scrolls
// from the summary to the first incident, then its call drawer opens.
// Nothing on the page is changed except what a reader does (scroll, open).
//
// Usage: node capture_report.cjs REPORT.html OUTDIR [WIDTH] [HEIGHT]
//   WIDTH x HEIGHT is the frame size in pixels (the terminal GIFs' size)
//   writes OUTDIR/f0000.png ... and OUTDIR/frames.json ([file, ms] pairs)
// Needs the playwright package (NODE_PATH) and a Chromium (its own, or CHROME=path).
const { chromium } = require("playwright");
const fs = require("node:fs");
const path = require("node:path");

(async () => {
  const [report, outDir, widthArg, heightArg] = process.argv.slice(2);
  const width = Number(widthArg || 1152);
  const height = Number(heightArg || 540);
  fs.mkdirSync(outDir, { recursive: true });
  const browser = await chromium.launch({ executablePath: process.env.CHROME || undefined });
  const url = "file://" + path.resolve(report);

  // The report is a centred column under a full-width notice: make the window as wide
  // as the column, so neither is cut, and scale it to fill WIDTH pixels.
  const probe = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "dark" });
  await probe.goto(url);
  const col = await probe.locator("main").boundingBox();
  await probe.close();
  const pad = 16;
  const clipW = Math.round(col.width) + 2 * pad;
  const viewH = Math.round(height * clipW / width);
  const page = await browser.newPage({
    viewport: { width: clipW, height: viewH }, colorScheme: "dark",
    deviceScaleFactor: width / clipW,
  });
  await page.goto(url);
  await page.evaluate(() => document.querySelector("#d1").removeAttribute("open"));
  await page.waitForTimeout(300);
  const clip = { x: 0, y: 0, width: clipW, height: viewH };

  const frames = [];
  let n = 0;
  async function shot(ms) {
    const f = `f${String(n++).padStart(4, "0")}.png`;
    await page.screenshot({ path: path.join(outDir, f), clip });
    frames.push([f, ms]);
  }
  const scrollTo = (y) => page.evaluate((v) => window.scrollTo(0, v), y);

  await scrollTo(0);
  await shot(1800);
  const cardTop = await page.evaluate(
    () => document.querySelector("#d1").parentElement.getBoundingClientRect().top + window.scrollY);
  const target = Math.max(0, cardTop - 24);
  const steps = 14;
  for (let i = 1; i <= steps; i++) {
    const t = i / steps;
    const ease = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
    await scrollTo(Math.round(target * ease));
    await shot(70);
  }
  await shot(900);
  await page.locator("#d1 > summary").click();
  await page.waitForTimeout(200);
  await shot(300);
  // The open drawer makes the page taller, so the scroll can finish its run.
  const from = await page.evaluate(() => window.scrollY);
  for (let i = 1; i <= 6; i++) {
    await scrollTo(Math.round(from + (target - from) * (1 - Math.pow(1 - i / 6, 2))));
    await shot(70);
  }
  await shot(4000);
  fs.writeFileSync(path.join(outDir, "frames.json"), JSON.stringify(frames));
  await browser.close();
})();
