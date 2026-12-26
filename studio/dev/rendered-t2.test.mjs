/*
 * T2 rendered falsifiers (browser-behavioral, no screenshots):
 *
 *  - U15 fresh-world: every T2 screen renders live content in a world built
 *    from nothing (the suite spins its own seeded server);
 *  - U10: the Spans tab renders EXACTLY the event sequence /traces serves
 *    for that run — names compared, DOM against wire;
 *  - U14/G14-4: a script probe inside the GraphView iframe can read neither
 *    the session cookie nor the parent DOM (opaque-origin sandbox).
 *
 * Runs like rendered-columns.test.mjs: STUDIO_TEST_BASE + STUDIO_TEST_DATA_DIR
 * name a live seeded server (tests/test_studio_rendering.py wires both).
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "../..");
const BASE = process.env.STUDIO_TEST_BASE ?? "http://127.0.0.1:8787";
const DATA_DIR = process.env.STUDIO_TEST_DATA_DIR ?? ".sp/studio-dev";

function loginUrl() {
  const output = execFileSync(
    "uv",
    [
      "run", "--frozen", "--no-sync", "python", "-m", "sp.gate", "login",
      "--data-dir", DATA_DIR, "--actor", "maya",
      "--base-url", `${BASE}/gate`,
    ],
    { cwd: REPO, encoding: "utf-8" },
  );
  return output.trim().split("\n").at(-1);
}

test("T2 screens render live; spans match the wire; the graph frame is sealed", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));

  await page.goto(loginUrl());
  await page.waitForLoadState("networkidle");

  // ---- fresh-world walk: every T2 destination shows its live material.
  const walk = [
    ["/library", "text=runbook-ingest"],
    ["/chat", "text=chatting with"],
    ["/run", "text=Operations"],
    ["/experiments", "text=📌 baseline"],
  ];
  for (const [route, marker] of walk) {
    await page.goto(`${BASE}${route}`);
    await page.waitForLoadState("networkidle");
    await page.locator(marker).first().waitFor({ timeout: 15000 });
  }

  // ---- U10/R6: the Spans tab renders EXACTLY the wire sequence — ids,
  // names, and kinds, in served order; nothing extra, nothing invented.
  const traced = await page.evaluate(async () => {
    const query = await fetch("/gate/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record: "manifest", role: "resolution" }),
    }).then((response) => response.json());
    for (const row of query.records) {
      const traces = await fetch(
        `/gate/traces?resolution=${encodeURIComponent(row.id)}`,
      ).then((response) => (response.ok ? response.json() : []));
      if (traces.length === 1) {
        return {
          id: row.id,
          spans: traces[0].spans.map((span) => ({
            id: span.id,
            name: span.name,
            kind: String(span.attributes["openinference.span.kind"] ?? ""),
          })),
        };
      }
    }
    return null;
  });
  assert.ok(traced, "the seeded world must hold at least one single-trace run");
  await page.goto(`${BASE}/runs/${encodeURIComponent(traced.id)}`);
  await page.getByRole("tab", { name: "Spans" }).click();
  await page.locator("text=Recorded events").first().waitFor();
  const renderedSpans = await page.locator("[data-span-id]").evaluateAll((rows) =>
    rows.map((row) => ({
      id: row.dataset.spanId,
      name: row.querySelector("[data-span-name]")?.textContent ?? "",
      kind: row.dataset.spanKind,
    })),
  );
  assert.deepEqual(
    renderedSpans,
    traced.spans,
    "the rendered sequence must equal the wire payload exactly — order, ids, names, kinds",
  );

  // ---- honest gap: a run the bridge never saw says so, loudly.
  const untraced = await page.evaluate(async () => {
    const query = await fetch("/gate/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record: "manifest", role: "resolution" }),
    }).then((response) => response.json());
    for (const row of query.records) {
      const traces = await fetch(
        `/gate/traces?resolution=${encodeURIComponent(row.id)}`,
      ).then((response) => (response.ok ? response.json() : []));
      if (traces.length === 0) return row.id;
    }
    return null;
  });
  assert.ok(untraced, "the seeded world keeps trace-less record() runs");
  await page.goto(`${BASE}/runs/${encodeURIComponent(untraced)}`);
  await page.getByRole("tab", { name: "Spans" }).click();
  await page.locator("text=honest gap").first().waitFor();

  // ---- U14 falsifier: the graph iframe runs at an opaque origin.
  const graphs = await page.evaluate(() =>
    fetch("/gate/graphs").then((response) => response.json()),
  );
  assert.ok(graphs.length > 0, "the dev world registers at least one graph space");
  await page.goto(`${BASE}/library/${graphs[0]}`);
  const frameElement = page.locator(`iframe[data-graph-view="${graphs[0]}"]`);
  await frameElement.waitFor();
  assert.equal(await frameElement.getAttribute("sandbox"), "allow-scripts");
  const frame = await (await frameElement.elementHandle()).contentFrame();
  assert.ok(frame, "the graph iframe must host a child frame");
  // waitForURL rides the navigation commit — a synchronous frames().find()
  // here races it and loses by single-digit milliseconds on any store.
  await frame.waitForURL(`**/gate/graphs/${graphs[0]}`, { timeout: 15000 });
  await frame.waitForLoadState();
  const probe = await frame.evaluate(() => {
    const result = { cookieReadable: true, parentReachable: true, bytes: 0 };
    result.bytes = document.body.innerHTML.length;
    try {
      void document.cookie;
    } catch {
      result.cookieReadable = false;
    }
    try {
      void window.parent.document.title;
    } catch {
      result.parentReachable = false;
    }
    return result;
  });
  assert.equal(probe.cookieReadable, false, "iframe could read the session cookie");
  assert.equal(probe.parentReachable, false, "iframe could reach the parent DOM");
  assert.ok(probe.bytes > 1000, "the frame hosts real visualize() output");

  // ---- R1: the Run form renders the instance's SAVED values, and a branch
  // flip re-derives the dependent set to exactly explore()'s other set.
  // WHICH knowledge base a profile serves is a BINDING its birth Resolution
  // names, not a value, so the profile is found by the exact version it was
  // born against — and the saved-value claim is proven on a knob whose saved
  // value really differs from the space default.
  const target = await page.evaluate(async () => {
    const support = await fetch(
      "/gate/instances/select?address=" +
        encodeURIComponent("knowledge-base/support-runbooks"),
    ).then((r) => r.json());
    const posture = await fetch("/gate/chat").then((r) => r.json());
    for (const candidate of posture.targets) {
      const version = await fetch(
        `/gate/resolve?identifier=${encodeURIComponent(candidate)}`,
      ).then((r) => r.json());
      const birth = (version.provenance ?? []).find(
        (edge) => edge.relation === "birth-resolution",
      );
      if (!birth) continue;
      const born = await fetch(
        `/gate/resolve?identifier=${encodeURIComponent(birth.target)}`,
      ).then((r) => r.json());
      const bound = (born.state?.bindings ?? []).find(
        (binding) => binding.name === "kb",
      );
      if (bound && bound.instance_version === support.version.id) {
        return { address: candidate, saved: born.state.chosen };
      }
    }
    return null;
  });
  assert.ok(target, "the seeded world holds a profile bound to the support KB");
  await page.goto(`${BASE}/run/${target.address}`);
  await page.locator("[data-parameter=prompt_additions]").waitFor();
  const displayedRules = await page
    .locator("[data-parameter=prompt_additions]")
    .textContent();
  assert.ok(
    displayedRules.includes("cite_sources"),
    "the form must display the instance's SAVED value, not the space default",
  );
  assert.equal(
    await page.locator("[data-parameter=knowledge_base]").count(),
    0,
    "the knowledge base is a binding now — never a form knob",
  );

  await page.goto(`${BASE}/run/demo-qa`);
  await page.locator("[data-parameter=splitter]").waitFor();
  const wordsSet = await page
    .locator("[data-parameter]")
    .evaluateAll((els) => els.map((el) => el.dataset.parameter));
  assert.deepEqual(wordsSet, ["splitter", "top_k", "word_minimum_score"]);
  await page.locator("[data-parameter=splitter]").selectOption("phrases");
  await page.locator("[data-parameter=phrase_minimum_score]").waitFor({
    timeout: 15000,
  });
  const phrasesSet = await page
    .locator("[data-parameter]")
    .evaluateAll((els) => els.map((el) => el.dataset.parameter));
  assert.deepEqual(
    phrasesSet,
    ["splitter", "top_k", "phrase_minimum_score"],
    "flipping the branch must render exactly explore()'s other dependent set",
  );
  assert.equal(
    await page.locator("[data-parameter=top_k]").getAttribute("max"),
    "1",
    "the flipped branch's bounds must be the served bounds",
  );

  // ---- R5: killed doors/bridges render VISIBLE error states — never an
  // empty-but-plausible screen. (503 keeps its honest-gap presentation;
  // these interceptions simulate transport/integrity failures.)
  const boom = (route) =>
    route.fulfill({
      status: 500,
      contentType: "application/json",
      body: JSON.stringify({ detail: "synthetic transport failure (test)" }),
    });

  await page.route("**/gate/chat", boom);
  await page.goto(`${BASE}/k/${target.address}`);
  await page
    .locator("text=The chat door could not be read")
    .waitFor({ timeout: 15000 });
  await page.unroute("**/gate/chat");

  await page.route("**/gate/manifests/**", boom);
  await page.goto(`${BASE}/k/${target.address}`);
  await page
    .locator("text=The case-set read failed")
    .waitFor({ timeout: 15000 });
  await page.unroute("**/gate/manifests/**");

  await page.route("**/gate/graphs", boom);
  await page.goto(`${BASE}/library`);
  await page
    .locator("text=The graph door could not be read")
    .waitFor({ timeout: 15000 });
  assert.ok(
    (await page.locator("td >> text=unavailable").count()) > 0,
    "the Kind column must say unavailable, never a plausible 'code'",
  );
  await page.unroute("**/gate/graphs");

  await page.route("**/gate/traces**", boom);
  await page.goto(`${BASE}/runs/${encodeURIComponent(traced.id)}`);
  await page.getByRole("tab", { name: "Spans" }).click();
  await page
    .locator("text=No events can be served for this run")
    .waitFor({ timeout: 15000 });
  await page.unroute("**/gate/traces**");

  assert.deepEqual(pageErrors, [], "no uncaught page errors across the walk");
});

test("R7: concurrent edits never revert — a stale explore cannot overwrite a newer one", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

  await page.goto(loginUrl());
  await page.waitForLoadState("networkidle");
  await page.goto(`${BASE}/run/demo-qa`);
  await page.locator("[data-parameter=top_k]").waitFor();
  await page.locator("[data-parameter=word_minimum_score]").waitFor();

  // Arrange the hammer: the FIRST value-bearing /explore resolves AFTER the
  // second. A generation guard must drop the stale first response; without
  // one, it silently reverts the field the second edit did not touch.
  let seen = 0;
  await page.route("**/gate/explore*", async (route) => {
    const withValues = route.request().url().includes("values=");
    if (!withValues) return route.continue();
    seen += 1;
    const delay = seen === 1 ? 2500 : 200; // first edit resolves last
    await new Promise((resolve) => setTimeout(resolve, delay));
    return route.continue();
  });

  // Edit 1 (top_k 2 -> 3), then immediately edit 2 (word_minimum_score 1 -> 0).
  await page.locator("[data-parameter=top_k]").fill("3");
  await page.locator("[data-parameter=top_k]").dispatchEvent("change");
  await page.locator("[data-parameter=word_minimum_score]").fill("0");
  await page.locator("[data-parameter=word_minimum_score]").dispatchEvent("change");

  // Let both explores resolve (the slow first one lands last).
  await page.waitForTimeout(4000);
  await page.unroute("**/gate/explore*");

  const topK = await page.locator("[data-parameter=top_k]").inputValue();
  const wms = await page.locator("[data-parameter=word_minimum_score]").inputValue();
  assert.equal(topK, "3", "the earlier edit's value must survive the later one landing");
  assert.equal(wms, "0", "the newer edit's value must never be reverted by a stale response");
});

test("R8: a dependency outage (503) renders a VISIBLE error, not the absent gap", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

  await page.goto(loginUrl());
  await page.waitForLoadState("networkidle");

  // The graph door's loopback identity check failed -> 503 (outage), not a
  // clean no-door. It must NOT be classified as "no graph door".
  await page.route("**/gate/graphs", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ detail: "loopback /session/me failed (simulated outage)" }),
    }),
  );
  await page.goto(`${BASE}/library`);
  await page
    .locator("text=The graph door could not be read")
    .waitFor({ timeout: 15000 });
  assert.equal(
    await page.locator("text=no graph door").count(),
    0,
    "a 503 outage must not read as the honest 'no graph door' absent gap",
  );
  await page.unroute("**/gate/graphs");

  // The genuinely-absent signal (404) still renders the honest gap.
  await page.route("**/gate/graphs", (route) =>
    route.fulfill({
      status: 404,
      contentType: "application/json",
      body: JSON.stringify({ detail: "this gate serves no graph door" }),
    }),
  );
  await page.goto(`${BASE}/library`);
  await page.locator("td >> text=no graph door").first().waitFor({ timeout: 15000 });
  assert.equal(
    await page.locator("text=The graph door could not be read").count(),
    0,
    "a genuine 404 absent-door must present the honest gap, not an error",
  );
  await page.unroute("**/gate/graphs");
});
