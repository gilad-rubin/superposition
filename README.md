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

The Python package is `superposition-sp`, imported as `sp`.

## Quickstart

```bash
git clone https://github.com/gilad-rubin/superposition.git
cd superposition
uv sync --frozen
```

Save this as `quickstart.py` and run it with `uv run python quickstart.py`. It
needs no API key and no running service:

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

## Use it in your project

```bash
uv add "superposition-sp[engine,phoenix] @ git+https://github.com/gilad-rubin/superposition"
```

The core (`import sp`, the Gate and its store) needs only FastAPI, httpx,
joserfc, OpenTelemetry's API and uvicorn. Everything else is an extra:

| Extra | Adds |
| --- | --- |
| `engine` | Configure, explore and replay [Hypster](https://github.com/gilad-rubin/hypster) spaces on [Hypergraph](https://github.com/gilad-rubin/hypergraph), with [Hyperrules](https://github.com/gilad-rubin/hyperrules) |
| `phoenix` | Traces in Arize Phoenix, and `sp.local` with its in-process worlds (`sp.local.sandbox`) |
| `s3` | Records in any S3-compatible bucket that honors `If-None-Match` |
| `demo` | PDF and YAML support for the handbook demo |

Hypster, Hypergraph, Hyperrules and
[Hypernote](https://github.com/gilad-rubin/hypernote) are installed from the
Git revisions recorded in `uv.lock`.

## Two doors to the Gate

The **Gate** is the one place that checks authority and writes records. A Host
reaches it two ways, with the same checks, records and typed refusals:

```python
world = sp.connect("http://gate.internal:8000")  # a separate gate process
world = sp.open(".sp/gate")                      # one box, this process
```

`sp.connect(url)` speaks HTTP to a gate running somewhere else, so any language
can hold a session. `sp.open(data_dir)` hosts the same FastAPI application in
your process, with no port and no network hop.
`sp.local.sandbox(operator=...)` is that door plus a fresh, disposable world.

Authority is read from the store on every request, so several instances over
one store stay consistent: a grant or a revocation needs no restart.

## Learn by example

- [`notebooks/`](notebooks/): three keyless notebooks on the record spine and
  the Gate, scopes and variants, and content revisions.
- [`projects/handbook_demo/`](projects/handbook_demo/): a small support
  handbook product with document ingestion, retrieval, a cited agent, a judge
  and releases, over five sample runbooks.
- [`studio/`](studio/): the React workspace over the Gate. Build it with
  `npm ci && npm run build` in `studio/`, start it with
  `uv run python studio/dev/seed.py`, and open
  <http://127.0.0.1:8787/gate/dev-login>.
- [`CONTEXT.md`](CONTEXT.md): the vocabulary, one definition per term.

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
uv sync --frozen
uv run pytest -m "not acceptance"   # the fast loop
uv run pytest                       # everything, including browser tests
```

The full suite also needs Studio's packages and a browser: run `npm ci` and
`npx playwright install chromium` in `studio/` first. No test needs an API key.

## License

[MIT](LICENSE). The bundled Inter font is under the SIL Open Font License 1.1.
