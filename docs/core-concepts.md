# Core concepts

Superposition records what your AI product runs and who may change it. This
page follows one setting from code to production, then defines the ten terms you
meet on the way. [`CONTEXT.md`](https://github.com/gilad-rubin/superposition/blob/main/CONTEXT.md)
has the full vocabulary.

## One setting, from code to live

A support product offers a credit of 5 USD per seat. One customer, Beacon, gets
15. Save this as `concepts.py` in the project from the
[quickstart](https://github.com/gilad-rubin/superposition#quickstart) and run it
the same way:

```python
import sp
from hypergraph import Graph, node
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

    # Beacon's own setting: a layer on Beacon's scope.
    beacon = maya.scopes.create(parent=sp.ROOT, path="beacon", reason="new customer")
    layer = maya.layers.create(
        name="beacon-support",
        space="support",
        overrides={"credit": 15},
        scope=beacon,
        reason="agreed in the contract",
    )
    configured = support.configure(scope=beacon)
    print("resolution:", configured.resolution.value("credit"))

    # Seal exactly that, then decide to make it live.
    release = maya.releases.seal(
        "beacon-support",
        {"settings": layer},
        evidence={"checked_by": "maya"},
        reason="first release",
        scope=beacon,
        builds=[configured],
    )
    decision = maya.propose_live(
        name="beacon-support",
        release=release,
        evidence=["checked by hand"],
        reason="ready",
        scope=beacon,
    )
    print("before:", decision.status)
    maya.decide(decision, option="set-live", reason="approved")
    print("live:", maya.live("beacon-support").release.id == release.id)
```

It prints:

```text
resolution: 15
before: pending
live: True
```

## Who acts

**Gate.** The one place that checks authority and writes records. Every write
goes through it, and it either stores a record or refuses. It never runs your
code or calls a model. Open it in your process with `sp.open(...)`, or
[run it on its own](https://github.com/gilad-rubin/superposition/blob/main/docs/run-a-gate.md)
and reach it with `sp.connect(...)`.

**Host.** Your process: a web server, a notebook, an evaluation job. The Host
owns the model clients and runs the graphs. It asks the Gate to record or change
something through a session, which `world.login(...)` opens for one actor.

**Actor.** A person or an agent with its own API key. An actor can do only what
its **grants** allow. A grant names an act, such as `instances.create`, a scope,
and an effect:

| Effect | What happens when the actor tries the act |
| --- | --- |
| `perform` | The Gate applies it |
| `propose` | If the act can wait for approval, as `instances.create` can, the Gate stores a pending decision and raises `sp.ApprovalRequired` |
| no grant | The Gate refuses with `sp.AuthorizationRefused` |

By default some acts, such as sealing a release or making it live, also require
the actor to be human, whatever its grants say.

## What runs

**Runnable.** A named definition you register: a function (its **space**) that
lists the possible settings and builds what you run. In the example, `support`
is the runnable and `support_space` is its space.

**Resolution.** The immutable record of one `configure(...)` call: the values
chosen, the defaults filled in and a digest of the code. It is not the running
object. That is `configured.runtime`, which your Host runs.

## Where settings live

**Scope.** A place in a tree that starts at `sp.ROOT`, such as one customer or
workspace. Grants, instances and decisions belong to a scope. A grant at a scope
also covers the scopes below it.

**Layer.** The settings one scope changes. `configure(scope=...)` reads the
layers from the root down to that scope. The deepest layer that sets a field
wins, and a field no layer sets keeps its default.

**Instance.** A named thing that gains versions over time: a prompt, a test set,
an agent, a layer. Each **instance version** is immutable, and records its
author and reason. `publish(...)` adds the next version and leaves the earlier
ones readable.

## How a change ships

**Decision.** The record of a change that needs someone's answer: what was
proposed, by whom, and who resolved it. While it is pending, nothing changes. If
the subject has moved since the proposal, the Gate refuses to apply it with
`sp.StaleSubject`.

**Release.** A sealed set of exact instance versions, with the resolutions built
from them when you pass `builds=`. A release never changes. A **deployment** is
the name your Host looks up with `session.live(name)`. It points at one release,
or at none, and only a decision moves it. To roll back, propose the earlier
release.

## Next steps

- [Quickstart](https://github.com/gilad-rubin/superposition#quickstart): an
  agent proposes a change and a person approves it.
- [Scopes and variants](https://github.com/gilad-rubin/superposition/blob/main/notebooks/02-scopes-and-variants.ipynb):
  a notebook with several layers over one runnable.
- [Run a Gate](https://github.com/gilad-rubin/superposition/blob/main/docs/run-a-gate.md):
  serve one Gate to several Hosts.
