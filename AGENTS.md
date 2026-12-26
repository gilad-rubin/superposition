# Superposition — agent operating notes

Superposition is the workspace around an AI product — record spine, gated
authority, connected surfaces (see README for the full framing).

## Vocabulary

- `CONTEXT.md` is **binding vocabulary** — use its terms exactly (Scope,
  Layer, Track/Pin/Seed, Kind Manifest, Judge-as-contract, …).
- ADR, PRD and `U`/`T`/`K` numbers in code comments are ids of design records
  kept outside this repository. The comment itself states what holds.
- `docs/decisions.md` records what was cut from the public API and why. Read it
  before you add an endpoint: gold sets, rubrics and labels are ordinary gated
  documents, and evaluation results belong to the product.

## Commands

- After any merge or pull, run `uv sync --frozen` BEFORE trusting pytest —
  test deps live in the lockfile; a stale venv errors on every invocation.
  Same for `npm ci` in `studio/` — the Studio rendering test shells out to
  `npm run build` and dies with exit 127 in a tree that never installed node
  deps.
- The loop: `uv run pytest -m "not acceptance"`. Full suite: `uv run pytest`.
- After Studio (TSX) changes, rebuild `studio/dist` (`npm run build` in
  studio/) or run `uv run pytest tests/test_studio_rendering.py` — that test
  is acceptance-marked, so the default loop NEVER rebuilds the dist a dev
  server serves; a green `-m "not acceptance"` run can still leave a stale UI
  on disk.
- The real-provider walkthrough (a local ritual): `OPENAI_API_KEY` from the
  untracked `.env`, then `uv run python scripts/walkthrough.py --data-dir
  <fresh dir>`. Never commit or print `.env`.

## Standing laws

- **The one yardstick for every sp design choice:** does it make building a
  high-quality AI product MEANINGFULLY cheaper than building it without sp?
  A piece that doesn't visibly pay against that yardstick doesn't ship.
- **Design-stage discipline: no edge-case engineering.** Design docs argue the
  HAPPY PATH. Crash windows, races, leases and retry choreography are out of
  scope until the design itself is validated end to end.
- **Business language is the conversation currency.** Design prose uses the
  product's own words (uploads log, birth certificate, the Beacon KB) —
  library class names and invented nouns are prototype-time details.
- **Greenfield: no backwards compatibility.** Superseded paths are deleted in
  the same change, never shimmed or aliased. Prefer the elegant, future-proof
  shape when it doesn't cost over-engineering.
- Nothing may couple to co-residence — the `sp://` address is the only
  coupling (ADR 0006).
- Never push red.
