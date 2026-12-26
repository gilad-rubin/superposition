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
      "run",
      "--frozen",
      "--no-sync",
      "python",
      "-m",
      "sp.gate",
      "login",
      "--data-dir",
      DATA_DIR,
      "--actor",
      "maya",
      "--base-url",
      `${BASE}/gate`,
    ],
    { cwd: REPO, encoding: "utf-8" },
  );
  return output.trim().split("\n").at(-1);
}

test("seeded cards render every declared column from current version state", async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();

  await page.goto(loginUrl());
  const address = "knowledge-base/handbook-kb";
  const card = page.locator(`[data-instance-address="${address}"]`);
  await card.waitFor();

  const { manifest, version } = await page.evaluate(async (identifier) => {
    const [kindResponse, versionResponse] = await Promise.all([
      fetch("/gate/kinds/knowledge-base"),
      fetch(`/gate/resolve?identifier=${encodeURIComponent(identifier)}`),
    ]);
    return {
      manifest: await kindResponse.json(),
      version: await versionResponse.json(),
    };
  }, address);
  const rendered = await card.locator("dl > div").evaluateAll((rows) =>
    Object.fromEntries(
      rows.map((row) => [
        row.querySelector("dt")?.textContent?.trim(),
        row.querySelector("dd")?.textContent?.trim(),
      ]),
    ),
  );

  assert.equal(version.state.documents, 2, "fixture must retain its two seeded docs");
  for (const column of manifest.columns) {
    assert.ok(
      Object.hasOwn(version.state, column.name),
      `current version lacks declared field ${column.name}`,
    );
    assert.equal(
      rendered[column.label],
      String(version.state[column.name]),
      `${column.label} rendered a label/default instead of current record state`,
    );
  }
});
