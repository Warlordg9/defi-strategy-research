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
    const pdf = await p.pdf({
      path: "runs/browser/report.pdf",
      preferCSSPageSize: true,
      printBackground: true,
    });
    assert.equal(
      (pdf.toString("latin1").match(/\/Type\s*\/Page\b/g) || []).length,
      1,
      "A4 report",
    );
    await p.click("#stress");
    assert.match(await text("#metrics"), /232,38/);
    await p.click("#base");
    await p.click("#explore");
    assert.match(await text("#dialogBody"), /51,06/);
    await p.click("details:first-of-type summary");
    assert.match(await text("#dialogBody"), /19,35/);
    await p.click("#next");
    assert.match(await text("#dialogBody"), /Резерв/);
    await p.click("#close");
    await p.click("[data-page=compare]");
    assert.equal(await p.locator("#rank tr").count(), 20);
    await p.click("[data-key=risk] button");
    assert.match(await text("#tests"), /−27,16/);
    await p.click("#explore");
    assert.match(await text("#dialogBody"), /20.06.2025/);
    await p.click("#agents summary");
    assert.match(await text("#agents"), /−15,73/);
    assert.equal(await p.locator(".agent").count(), 4);
    await p.click("#close");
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
    assert.match(await text("#proof"), /ba77e753df9f/);
    const audit = JSON.parse(fs.readFileSync("examples/review/expected.json"));
    for (const [mode, expected] of [
      ["base", audit.base],
      ["stress", audit.double_cost],
    ]) {
      const actual = await p.evaluate((mode) => summary("client", mode), mode);
      for (const [a, b] of Object.entries({
        net: "net",
        trade: "trade_net",
        interest: "interest",
        edge: "excess",
        without: "without_best_month",
        benchmark: "benchmark",
      }))
        assert.equal(actual[a].toFixed(6), expected[b]);
      assert.equal(actual.best, expected.best_month);
      assert.equal(actual.wins, expected.winning_entries);
      assert.equal(+(100 * actual.dd).toFixed(6), expected.drawdown_pct);
    }
    const input = fs.readFileSync("examples/review/ridge.csv", "utf8");
    const adjusted = input.trim().split("\n");
    const i = adjusted.findIndex((line) => line.split(",")[3] === "1");
    const fields = adjusted[i].split(",");
    fields[5] = (+fields[5] + 1).toFixed(6);
    adjusted[i] = fields.join(",");
    await p.click("#upload");
    for (const bad of [
      [adjusted[0], adjusted[1], adjusted[1]].join("\n"),
      input.replace("23:00:00Z", "23:00:00.001Z"),
    ]) {
      await p.setInputFiles("#file", {
        name: "reject.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(bad),
      });
      await p.waitForSelector("#error:not(:empty)");
      await p.waitForFunction(
        () => document.querySelector("#file").value === "",
      );
    }
    await p.setInputFiles("#file", {
      name: "cost.csv",
      mimeType: "text/csv",
      buffer: Buffer.from(adjusted.join("\n")),
    });
    await p.waitForSelector("#modal", { state: "hidden" });
    assert.match(await text("#metrics"), /250,47/);
    await p.click("#stress");
    assert.match(await text("#metrics"), /230,38/);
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
