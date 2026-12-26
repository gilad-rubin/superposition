# Superposition

**The record-and-authority layer for AI products.**

Every AI product ends up rebuilding the same workspace: ingestion, retrieval,
chat, evaluation, feedback and review. Superposition gives those parts one
shared record, so you can hand the product to domain experts and to agents:

- **Every change is an exact, traceable fact.** Configurations, content and
  releases are immutable records with stable addresses.
- **Every actor holds exactly the authority it was granted.** When an agent
  asks for more, the request waits as a decision for a person.
- **Your stack keeps running natively.** Superposition records and authorizes.
  It never proxies your model calls or owns your runtime.

The Python package is `superposition-py`, imported as `sp`. (The PyPI project
named `sp` is unrelated.)

## Quickstart

Superposition is in beta. Install it from PyPI with `uv`:

```bash
uv init --python 3.13 support-desk && cd support-desk
uv add "superposition-py[engine]>=0.1.0b2"
```

Or with `pip`, in a virtual environment on Python 3.11 or later:

```bash
pip install "superposition-py[engine]>=0.1.0b2"
```

Keep the `>=0.1.0b2`: it lets the installer pick a beta of Superposition without
allowing prereleases of everything else.

Upgrading from `0.1.0b1`? It cannot open a store created by `0.1.0b2`, so back up
first: see [Upgrading a store](https://github.com/gilad-rubin/superposition/blob/main/docs/decisions.md#upgrading-a-store-from-010b1).

The quickstart needs one extra: `engine` configures and runs the space. The
sandbox itself, `sp.local.sandbox`, is in the core.

Save this as `quickstart.py` and run it with `uv run python quickstart.py`, or
`python quickstart.py` if you used `pip`. It needs no API key and no running
service:

```python
import sp
from hypergraph import Graph, SyncRunner, node
from hypster import HP


@node(output_name="answer")
def answer(question: str, credit: int) -> str:
    return f"{question} Offer {credit} USD per seat."


def support_space(hp: HP) -> Graph:
    credit = hp.int(5, name="credit", min=0)
    return Graph([answer], name="support").bind(credit=credit)


with sp.local.sandbox(operator="maya") as world:
    maya = world.login()
    support = maya.runnables.register("support", space=support_space)

    # Configuring records exactly what will run. The runtime stays native.
    configured = support.configure(values={"credit": 10})
    result = SyncRunner().run(configured.runtime, {"question": "SLA breach?"})
    print(result["answer"], configured.resolution.id)

    # An agent may propose a change. A person decides.
    bot = maya.actors.add(
        name="bot", kind="agent", role="agent", reason="drafts settings"
    )
    agent = world.login(bot.credential)
    try:
        agent.instances.create(
            kind="product-variant",
            name="support-desk",
            using="support",
            values={"credit": 20},
            scope=sp.ROOT,
            reason="raise the credit",
        )
    except sp.ApprovalRequired as parked:
        maya.decide(parked.decision, option="create", reason="agreed")

    print(maya.instances.select("product-variant/support-desk").version.id)
```

It prints the answer with the id of the exact configuration behind it, then the
id of the version that Maya approved. The ids differ on every run:

```text
SLA breach? Offer 10 USD per seat. sp://manifest/30fec58e9acbe244ac0cb66c393d159d049454ee1aadb4c352dfb7ad4fde1935
sp://manifest/d09d1f687d7b8ba1f9cc3a6c0939e98a09ccbce9af2f7427fd7a8957afc7e9a3
```

[Core concepts](https://github.com/gilad-rubin/superposition/blob/main/docs/core-concepts.md)
explains the terms used here on one page.

## What each extra adds

The core (`import sp`, the Gate and its store) needs only FastAPI, httpx,
joserfc, OpenTelemetry's API, uvicorn and the libraries under them. Everything
else is an extra:

| Extra | Adds |
| --- | --- |
| `engine` | Configure, explore and replay [Hypster](https://github.com/gilad-rubin/hypster) spaces on [Hypergraph](https://github.com/gilad-rubin/hypergraph) |
| `phoenix` | Traces in Arize Phoenix (`sp.PhoenixBridge`), and `sp.local`'s in-memory trace bridges |
| `s3` | [Records in any S3-compatible bucket](https://github.com/gilad-rubin/superposition/blob/main/docs/s3-records.md) that honors `If-None-Match` |

## Two doors to the Gate

The **Gate** is the one place that checks authority and writes records. A Host
reaches it two ways, with the same checks, records and typed refusals:

```python
world = sp.connect("http://gate.internal:8000")  # a separate gate process
world = sp.open(".sp/gate")                      # one box, this process
```

`sp.connect(url)` speaks HTTP to a gate running somewhere else, so any language
can hold a session; [Run a Gate](https://github.com/gilad-rubin/superposition/blob/main/docs/run-a-gate.md)
shows how to start one. `sp.open(data_dir)` hosts the same FastAPI application in
your process, with no port and no network hop.
`sp.local.sandbox(operator=...)` is that door plus a fresh, disposable world.

Authority is read from the store on every request, so several instances over
one data directory stay consistent: a grant or a revocation needs no restart.
Over S3, each server answers from its own copy of the records and brings it up to
date as requests arrive, so a key revoked on one server stops working on the
others within `max_staleness`, 1 second by default. If S3 can't be read past that
bound, authenticated requests fail with HTTP 500 rather than trust an old key;
see [Several servers on one bucket](https://github.com/gilad-rubin/superposition/blob/main/docs/s3-records.md#several-servers-on-one-bucket).

## Learn by example

These run from a checkout: see [Development](https://github.com/gilad-rubin/superposition#development).

- [`notebooks/`](https://github.com/gilad-rubin/superposition/tree/main/notebooks): three keyless notebooks on the record spine and
  the Gate, scopes and variants, and content revisions.
- [`projects/handbook_demo/`](https://github.com/gilad-rubin/superposition/tree/main/projects/handbook_demo): a small support
  handbook product with document ingestion, retrieval, a cited agent, a judge
  and releases, over five sample runbooks.
- [`studio/`](https://github.com/gilad-rubin/superposition/tree/main/studio): the React workspace over the Gate. Build it with
  `npm ci && npm run build` in `studio/`, start it with
  `uv run python studio/dev/seed.py`, and open
  <http://127.0.0.1:8787/gate/dev-login>.
- [`CONTEXT.md`](https://github.com/gilad-rubin/superposition/blob/main/CONTEXT.md): the vocabulary, one definition per term.
- [`docs/decisions.md`](https://github.com/gilad-rubin/superposition/blob/main/docs/decisions.md): what was cut from the public API,
  what to use instead, and how to upgrade a store.

### The full walkthrough

`scripts/walkthrough.py` takes the handbook demo from an empty Gate to a live,
traced release. It sends traces to a local Phoenix, which you start in a
separate terminal with your own long random secrets:

```bash
export PHOENIX_ENABLE_AUTH=True
export PHOENIX_SECRET=replace-with-your-own-server-secret-1
export PHOENIX_ADMIN_SECRET=replace-with-your-own-admin-secret-2
export PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD=Admin-pass-1234!
uv run phoenix serve
```

Create an API key for your Phoenix user, then point the walkthrough at it:

```bash
export SP_PHOENIX_URL=http://127.0.0.1:6006
export SP_PHOENIX_PROJECT=superposition-walkthrough
export SP_PHOENIX_API_KEY=YOUR_PHOENIX_API_KEY
uv run python scripts/walkthrough.py \
  --deterministic-model \
  --data-dir .sp/walkthrough-gate-deterministic
```

To use the real OpenAI provider, leave out `--deterministic-model`:

```bash
export OPENAI_API_KEY=YOUR_API_KEY
uv run python scripts/walkthrough.py --data-dir .sp/walkthrough-gate
```

Each run needs a fresh `--data-dir`. The script starts and stops only its own
Gate and reuses the Phoenix you started.

## Development

```bash
git clone https://github.com/gilad-rubin/superposition.git
cd superposition
uv sync --frozen
uv run pytest -m "not acceptance"   # the fast loop
uv run pytest                       # everything, including browser tests
```

The full suite also needs Studio's packages and a browser: run `npm ci` and
`npx playwright install chromium` in `studio/` first. No test needs an API key.

A checkout installs Hypster, Hypergraph,
[Hyperrules](https://github.com/gilad-rubin/hyperrules) (for the handbook demo)
and [Hypernote](https://github.com/gilad-rubin/hypernote) (for the notebooks)
from the Git revisions recorded in `uv.lock`.

## License

[MIT](https://github.com/gilad-rubin/superposition/blob/main/LICENSE). The bundled Inter font is under the SIL Open Font License 1.1.
