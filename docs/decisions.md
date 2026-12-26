# Decisions

What changed in the public API, when, and what to use instead. ADR numbers are
ids of design records kept outside this repository.

## 26 December 2026: six unused endpoints are cut before `0.1.0`

Amends ADR 0006 and ADR 0010.

No product called these six, so they go before the first stable release, with
their client methods, store writes and Studio screens. None is kept as an alias.

| Removed | Use instead |
| --- | --- |
| `POST` and `GET /verdicts`, `Session.file_verdict`, `Session.verdicts` | Labels and rubrics are the product's, as ordinary gated documents or in its own store |
| `POST /test-sets/{instance}/golden-proposals`, `Session.propose_golden` | Publish or propose the test set's next version, like any document |
| `GET /evaluations/compare`, `Session.compare_evaluations`, Studio's Experiments screens | Evaluation results belong to the product, which compares them |
| `POST /layers/promote`, `Layers.promote` | `layers.set` on the upper layer, then on the lower one |
| `POST /tags/move`, `Session.tags` | Pin a version (`kind/name@v7`), or deploy a release |
| `GET /scopes/impact`, `Session.impact` | `session.query(...)` over the scope |

What follows from it:

- **Gold sets, rubrics and labels are ordinary gated documents.** The built-in
  `test-set` kind is now a document kind. Its cases are the `items` of its
  content: a person publishes the next version, and an agent proposes it.

  ```python
  goldens = session.instances.select("test-set/support-goldens")
  content = goldens.content()
  goldens.propose(
      content={**content, "items": [*content["items"], case]},
      reason="keep this regression",
  )
  ```

  `session.test_set(version)` still reads the cases, and `retire_case` still
  takes one out with a reason.
- **Edges stay, but a new track edge is refused.** A track edge follows a tag,
  and nothing moves a tag any more, so `POST /edges` answers `409` to
  `"mode": "track"` and `Session.edges` has no `track`. Pin a version with
  `edges.pin` instead. A track edge an older store already holds still lists,
  folds, travels with a scope template, and can be repointed to a pin.
- **A store written before this still opens.** Its recorded tag moves,
  promotions and admitted cases read as before, and its tags still resolve. Its
  test sets take new cases as documents. A promotion that was still waiting can
  be rejected but no longer applied; a case that was still waiting can be
  approved or retired. Verdicts were never in the store: they stay in Phoenix,
  as annotations on their spans.
- **`sp.local` needs no extra.** `sp.local.sandbox(...)` and the in-process Gate
  run on the core install. Only the trace bridges need `[phoenix]`, which stays
  optional: `sp.PhoenixBridge`, `sp.local.InMemoryBridge` and
  `sp.local.RecordedBridge`. Without it they raise an error that names it.

### Upgrading a store from `0.1.0b1`

`0.1.0b2` opens a store that `0.1.0b1` created. The other way round fails:
`0.1.0b1` cannot open a store created by `0.1.0b2`, because that store no longer
lists the acts that were cut. It stops with a `RuntimeError` that starts
`incompatible store schema: native action policies are missing`.

Treat the upgrade as one-way. Back up the data directory first, and upgrade every
process that shares the records.

## 26 December 2026: an explicit `None` is not a pin

Narrows ADR 0014.

`propose_live(expected_current=...)` and `layers.set(expected=...)` say what the
caller believes is current, so that a change based on something older is refused.
`None` used to read as "no check", which hid a caller that had looked and found
nothing.

| The caller passes | What happens |
| --- | --- |
| nothing (the parameter is left out) | Unbound: no check |
| an exact release, or a layer version | Applies only while that one is current |
| `expected_current=sp.NOTHING_LIVE` | Applies only if nothing is live now, before the first release or after one is taken off |
| `None` | `TypeError`, before any request |
| JSON `null` on the wire | `422`: leave the field out |

`layers.set` has no counterpart to `NOTHING_LIVE`, since a layer always has a
current version.
