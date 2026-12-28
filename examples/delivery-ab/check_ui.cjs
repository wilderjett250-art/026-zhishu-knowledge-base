// Run in a Node environment with Playwright and Edge. No server or live database.
const { chromium } = require("playwright");
const { pathToFileURL } = require("node:url");
const { join } = require("node:path");
const assert = require("node:assert/strict");

async function exercise(browser, version, width) {
  const page = await browser.newPage({
    viewport: { width, height: width === 1280 ? 720 : 844 },
    reducedMotion: width === 320 ? "reduce" : "no-preference",
  });
  try {
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    const q = selector => page.locator(selector);
    const check = async (written, pending) => {
      assert.deepEqual(await q("#stats b").allTextContents(), ["120", written, "12", pending]);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    };
    await page.goto(pathToFileURL(join(__dirname, version, "index.html")).href);
    await check("102", "6");
    await q('button[data-id="4"]').click();
    assert(!await q("#retry").isVisible());
    await page.keyboard.press("Escape");
    await q("#view").selectOption("issues");
    await page.reload();
    assert.equal(await q("#body tr").count(), 2);
    await q("#reset").click();

    const target = version === "A" ? q("#retry") : q("#direct");
    if (version === "A") await q('button[data-id="6"]').press("Enter");
    else assert(await target.evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
    await target.press("Enter");
    await target.evaluate(el => el.click());
    await q("#view").selectOption("issues");
    await q("#note").getByText(/已补入/).waitFor();
    await check("104", "4");
    assert.equal(await q("#body tr").count(), 1);
    await page.reload();
    await check("104", "4");
    assert.equal(await q('button[data-id="4"]').count(), 1);
    if (version === "B") {
      await q("#receipt").click();
      assert.match(await q("#msg").innerText(), /104/);
      assert(!await q("#retry").isVisible());
      await q("#close").click();
    }
    await q("#reset").click();
    await check("102", "6");
    assert.deepEqual(errors, []);
    console.log(version, width, "PASS");
  } finally {
    await page.close();
  }
}

async function main() {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  try {
    for (const version of ["A", "B"]) {
      for (const width of [1280, 390, 320]) await exercise(browser, version, width);
    }
  } finally {
    await browser.close();
  }
}

main().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
