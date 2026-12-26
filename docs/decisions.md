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
- **Edges stay**, with `edges.track`, `edges.pin` and `edges.repoint`. A track
  edge follows a tag, and nothing moves a tag any more, so it works only for the
  tags a store already holds. In a new store, pin.
- **A store written before this still opens.** Its recorded tag moves,
  promotions, admitted cases and verdicts read as before, and its tags still
  resolve. Its test sets take new cases as documents. A promotion that was still
  waiting can be rejected but no longer applied; a case that was still waiting
  can be approved or retired.
- **`sp.local` needs no extra.** `sp.local.sandbox(...)` and the in-process Gate
  run on the core install. Only the trace bridges need `[phoenix]`, which stays
  optional: `sp.PhoenixBridge`, `sp.local.InMemoryBridge` and
  `sp.local.RecordedBridge`. Without it they raise an error that names it.
