const { chromium } = require("playwright");
const fs = require("node:fs");
const { pathToFileURL } = require("node:url");
const assert = require("node:assert/strict");

(async () => {
  const browser = await chromium.launch();
  try {
    const p = await browser.newPage({
      viewport: { width: 1440, height: 1010 },
      locale: "ru-RU",
    });
    p.setDefaultTimeout(5000);
    const errors = [],
      network = [];
    p.on("pageerror", (e) => errors.push(String(e)));
    p.on("request", (req) => {
      if (req.url().startsWith("http")) network.push(req.url());
    });
    await p.goto(pathToFileURL("docs/Strategy_Review.html").href);
    const text = async (id) => p.locator(id).innerText();
    assert.match(await text("#metrics"), /251,47/);
    fs.mkdirSync("runs/browser", { recursive: true });
    await p.screenshot({ path: "runs/browser/overview.png", fullPage: true });
    await p.pdf({
      path: "runs/browser/report.pdf",
      preferCSSPageSize: true,
      printBackground: true,
    });
    await p.click("#stress");
    assert.match(await text("#metrics"), /232,38/);
    await p.click("#base");
    await p.click("#explore");
    assert.match(await text("#dialogBody"), /51,06/);
    await p.click("summary");
    assert.match(await text("#dialogBody"), /19,35/);
    await p.click("#next");
    assert.match(await text("#dialogBody"), /Резерв/);
    await p.click("#close");
    await p.click("[data-page=compare]");
    assert.equal(await p.locator("#rank tr").count(), 20);
    await p.click("[data-key=risk] button");
    assert.match(await text("#tests"), /−27,16/);
    await p.click("[data-page=log]");
    await p.click("#only");
    assert.equal(await p.locator("#records tr").count(), 69);
    await p.click("[data-page=overview]");
    await p.selectOption("#strategy", "ridge");
    const results = JSON.parse(fs.readFileSync("docs/v4/results.json"));
    const snapshots = await p.evaluate(() => {
      const out = [];
      for (const g of ["all", "known", "prior", "extra25", "extra26"]) {
        document.querySelector("#period").value = g;
        render();
        for (const k of keys)
          for (const mode of ["base", "stress"]) {
            const s = summary(k, mode);
            out.push([g, k, mode, s.net, s.count]);
          }
      }
      return out;
    });
    for (const [g, k, mode, v, count] of snapshots) {
      const ref = results[g].methods[k];
      assert.ok(Math.abs((mode === "base" ? ref.net : ref.stress) - v) < 1e-7);
      assert.equal(ref.entries, count);
    }
    await p.selectOption("#period", "all");
    await p.setViewportSize({ width: 390, height: 844 });
    assert.ok(
      await p.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    await p.screenshot({ path: "runs/browser/mobile.png", fullPage: true });
    await p.click("#upload");
    await p.setInputFiles("#file", {
      name: "bad.csv",
      mimeType: "text/csv",
      buffer: Buffer.from("bad"),
    });
    await p.waitForSelector("#error:not(:empty)");
    await p.setInputFiles("#file", "examples/review/ridge.csv");
    await p.waitForSelector("#modal", { state: "hidden" });
    assert.match(await text("#metrics"), /251,47/);
    await p.click("#stress");
    assert.match(await text("#metrics"), /232,38/);
    await p.click("#reset");
    assert.deepEqual(network, []);
    assert.deepEqual(errors, []);
    console.log(
      "200 comparisons, import, channel isolation, receipt and responsive view OK",
    );
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
