# Deploying the gate and a host — the shapes that work

## The gate is a service, not a library

- Durable: `python -m sp.gate <data_dir>` — a small FastAPI+SQLite service
  with one tiny volume. Operator bootstrap prints the credential exactly
  once; store it as a secret, never in a repo.
- Disposable (tests, notebooks): `sp.local.sandbox(operator=…)` — the SAME
  gate mounted in-process. A caller-supplied `data_dir` is kept; a temp one
  is cleaned. Tests boot the sandbox in one fixture line; never mock the
  gate.

## The env contract

The SDK reads `SP_GATE_URL` (connect) and `SP_API_KEY` (login) from the
process environment and deliberately never parses `.env` — loading `.env` is
the application's move (direnv, dotenv, platform secrets). A host that
requires the gate should fail at STARTUP on a missing/unreachable gate, the
way it would on a missing database — loudly, naming the fix.

## One image, N commands

A host and the gate share one Python environment: build ONE image; services
differ by command only (uvicorn for the host, `python -m sp.gate` for the
gate). Local = docker compose: two services, named volumes, the host
reaching the gate by service name. Remote = the same image on any container
platform: two services, per-service volumes, the gate on PRIVATE networking
only, and scheduled jobs as short-lived runs of the same image (one
authenticated HTTP call, then exit). The parity rule: data paths, service
names, health routes, and env names identical between compose and the
platform — only volume provisioning, backups, and cron scheduling differ.

## Sibling checkouts vs build contexts

Workspace repos installed as uv path sources (`../superposition`, engines)
are invisible to a platform's git build context. The Dockerfile clones each
sibling at a PINNED SHA into the parent layout the path sources expect, then
`uv sync --frozen`. Pins live in ARGs at the top with a dated comment — an
unpinned sibling clone is a nondeterministic build.

## Anti-patterns

- A self-hosted PaaS running on a managed PaaS — a control plane managing
  workloads the platform already manages.
- The gate on a public domain. It has one client: the host. Private
  networking only.
- A backup container reaching into another service's live volume — use the
  platform's volume backups or an app-owned export endpoint, and record the
  platform's restore limitations instead of discovering them during an
  incident.
- Divergent local and remote run modes ("compose does X, prod does Y") —
  every divergence is a class of bug tests cannot catch.
