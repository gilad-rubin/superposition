/*
 * Screenshots of every Studio screen at one viewport (U6).
 *
 * Prereqs: the dev server up (`uv run python studio/dev/seed.py`) with a
 * fresh studio build in studio/dist. This script mints its own one-time
 * login link through the gate CLI, walks every screen and captures the app
 * frame element.
 *
 * Usage: node studio/dev/screens.mjs
 *   [--base http://127.0.0.1:8787] [--data-dir .sp/studio-dev]
 *   [--out studio/dev/shots]
 */

import { execSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "../..");

function arg(name, fallback) {
  const index = process.argv.indexOf(`--${name}`);
  return index >= 0 ? process.argv[index + 1] : fallback;
}

const BASE = arg("base", "http://127.0.0.1:8787");
const DATA_DIR = arg("data-dir", ".sp/studio-dev");
const OUT = arg("out", path.join(HERE, "shots"));
const VIEWPORT = { width: 1280, height: 900 };

function loginUrl() {
  const output = execSync(
    `uv run python -m sp.gate login --data-dir ${DATA_DIR} --actor maya ` +
      `--base-url ${BASE}/gate`,
    { cwd: REPO, encoding: "utf-8" },
  );
  const lines = output.trim().split("\n");
  return lines[lines.length - 1];
}

async function shootFrame(page, file) {
  const frame = page.locator("[data-shot=frame], .app").first();
  await frame.screenshot({ path: path.join(OUT, file) });
  console.log(`  ${file}`);
}

async function main() {
  mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: VIEWPORT });

  console.log("screens:");
  await page.goto(loginUrl());
  await page.waitForLoadState("networkidle");
  await shootFrame(page, "hub.png");

  const kinds = await page.evaluate(() =>
    fetch("/gate/kinds").then((response) => response.json()),
  );
  for (const manifest of kinds) {
    await page.goto(`${BASE}/k/${manifest.kind}`);
    await page.waitForLoadState("networkidle");
    await shootFrame(page, `kind-${manifest.kind}.png`);
  }

  for (const screen of ["pending", "intake", "runs"]) {
    await page.goto(`${BASE}/${screen}`);
    await page.waitForLoadState("networkidle");
    await shootFrame(page, `${screen}.png`);
  }

  const firstRun = await page.evaluate(() =>
    fetch("/gate/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record: "manifest", role: "resolution" }),
    })
      .then((response) => response.json())
      .then((result) => result.records.at(-1)?.id ?? null),
  );
  if (firstRun) {
    await page.goto(`${BASE}/runs/${encodeURIComponent(firstRun)}`);
    await page.waitForLoadState("networkidle");
    await shootFrame(page, "trace.png");
  }

  // a TRACED run's spans view (U10)
  const tracedRun = await page.evaluate(async () => {
    const query = await fetch("/gate/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record: "manifest", role: "resolution" }),
    }).then((response) => response.json());
    for (const row of query.records) {
      const traces = await fetch(
        `/gate/traces?resolution=${encodeURIComponent(row.id)}`,
      ).then((response) => (response.ok ? response.json() : []));
      if (traces.length === 1) return row.id;
    }
    return null;
  });
  if (tracedRun) {
    await page.goto(`${BASE}/runs/${encodeURIComponent(tracedRun)}`);
    await page.waitForLoadState("networkidle");
    await page.getByRole("tab", { name: "Spans" }).click();
    await page.waitForTimeout(400);
    await shootFrame(page, "trace-spans.png");
  }

  // chat with one real exchange (U11 — the reply is a recorded run)
  await page.goto(`${BASE}/chat`);
  await page.waitForLoadState("networkidle");
  await page
    .locator("input[placeholder*='handbook question']")
    .fill("What service credit does the SLA runbook specify?");
  await page.getByRole("button", { name: "Send" }).click();
  await page.locator("a:has-text('view trace')").first().waitFor({ timeout: 30000 });
  await page.locator("summary:has-text('Events')").click();
  await page.waitForTimeout(400);
  await shootFrame(page, "chat.png");

  // run list + an agent run surface (U12)
  await page.goto(`${BASE}/run`);
  await page.waitForLoadState("networkidle");
  await shootFrame(page, "run-list.png");
  const agentTarget = await page.evaluate(() =>
    fetch("/gate/chat")
      .then((response) => (response.ok ? response.json() : null))
      .then((posture) => posture?.targets?.[0] ?? null),
  );
  if (agentTarget) {
    await page.goto(`${BASE}/run/${agentTarget}`);
    await page.waitForLoadState("networkidle");
    await shootFrame(page, "run-agent.png");
  }

  // library + an op detail hosting the graph frame (U14)
  await page.goto(`${BASE}/library`);
  await page.waitForLoadState("networkidle");
  await shootFrame(page, "library.png");
  const graphed = await page.evaluate(() =>
    fetch("/gate/graphs")
      .then((response) => (response.ok ? response.json() : []))
      .then((names) => names[0] ?? null),
  );
  if (graphed) {
    await page.goto(`${BASE}/library/${graphed}`);
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(800); // the embedded React Flow settles
    await shootFrame(page, "op-detail.png");
  }

  // the versions/ship tab on an agent-shaped instance (U13)
  if (agentTarget) {
    await page.goto(`${BASE}/k/${agentTarget}`);
    await page.waitForLoadState("networkidle");
    await page.getByRole("tab", { name: "Versions" }).click();
    await page.waitForTimeout(400);
    await shootFrame(page, "instance-versions.png");
  }

  // the test-set cases surface (U14 datasets)
  const testSet = await page.evaluate(async () => {
    const query = await fetch("/gate/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record: "instance" }),
    }).then((response) => response.json());
    for (const row of query.records) {
      const version = await fetch(
        `/gate/resolve?identifier=${encodeURIComponent(row.id)}`,
      ).then((response) => response.json());
      const cases = await fetch(`/gate/manifests/${version.id}/test-set`);
      if (cases.ok) return row.id;
    }
    return null;
  });
  if (testSet) {
    await page.goto(`${BASE}/k/${testSet}`);
    await page.waitForLoadState("networkidle");
    await page.getByRole("tab", { name: "Cases" }).click();
    await page.waitForTimeout(400);
    await shootFrame(page, "dataset-detail.png");
  }

  // experiments + the compare grid (U14)
  await page.goto(`${BASE}/experiments`);
  await page.waitForLoadState("networkidle");
  await shootFrame(page, "experiments.png");
  const compareLink = page.getByRole("link", { name: /compare vs/ }).first();
  if (await compareLink.count()) {
    await compareLink.click();
    await page.waitForLoadState("networkidle");
    await page.locator("text=changed parameter").waitFor();
    await page.waitForTimeout(300);
    await shootFrame(page, "compare.png");
  }

  await browser.close();
  console.log(`shots in ${OUT}`);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
