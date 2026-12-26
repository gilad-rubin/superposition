/*
 * Evaluate ▸ Experiments — frozen evaluations rendered from records (U14). The list is every evaluation the gate's bridge holds;
 * the compare grid is `compare_evaluations` output — computed by sp's ONE
 * implementation and served by the gate, never re-derived in the UI.
 *
 * The metric set is a vector, declared per eval (never one blended score): the
 * compare header renders one segment per declared metric.
 */

import { Link, useParams } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ScreenHeader } from "@/components/screen-header";
import { gate } from "@/lib/gate";
import { shortId } from "@/lib/format";
import type { Evaluation, EvaluationComparison } from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import { useState } from "react";

function aggregateLine(evaluation: Evaluation): string {
  return evaluation.aggregates
    .map((item) => `${item.metric} ${item.passed}/${item.total}`)
    .join(" · ");
}

export function ExperimentsScreen() {
  const { data, error, loading } = useGate<Evaluation[]>(async () => {
    /* The bridge lists traces in id order; the pinned baseline is the
     * OLDEST target resolution — record time, never list position. */
    const evaluations = await gate.evaluations();
    const stamps = new Map<string, string>();
    await Promise.all(
      evaluations.map(async (evaluation) => {
        const target = await gate.resolve(evaluation.target_resolution);
        stamps.set(evaluation.trace_id, target.created_at);
      }),
    );
    return [...evaluations].sort((a, b) =>
      (stamps.get(a.trace_id) ?? "").localeCompare(stamps.get(b.trace_id) ?? ""),
    );
  }, []);

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb="Evaluate ▸ Experiments"
        title="Experiments"
        right={
          <span className="text-caption text-muted-foreground">
            a comparison is what justifies publishing and making live
          </span>
        }
      />
      {loading && <div className="text-caption text-muted-foreground">Loading…</div>}
      {error && (
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">No evaluations can be served</b>
          <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
        </div>
      )}
      {data && data.length === 0 && (
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">No experiments yet</b>
          <span className="text-caption">
            Admit gold cases, then run an evaluation — the comparison grid is what
            justifies publishing and making live.
          </span>
        </div>
      )}
      {data && data.length > 0 && (
        <Card className="overflow-hidden p-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Experiment</TableHead>
                <TableHead>Test set · cases</TableHead>
                <TableHead>Target</TableHead>
                <TableHead>Metrics</TableHead>
                {/* polish (design review P1): the actions column hugs its
                    control instead of floating on unclaimed table width */}
                <TableHead className="w-px" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.map((evaluation, index) => {
                const baseline = data[0];
                const isBaseline = index === 0;
                return (
                  /* polish (design review P1): no row-level clickable
                     affordance — only the explicit controls navigate */
                  <TableRow key={evaluation.trace_id}>
                    <TableCell>
                      <span className="font-mono text-caption">
                        {shortId(evaluation.trace_id)}
                      </span>
                      {isBaseline && (
                        <Badge color="blue" className="ml-2" title="the pinned baseline column">
                          📌 baseline
                        </Badge>
                      )}
                    </TableCell>
                    <TableCell>
                      <span className="font-mono text-caption">
                        {shortId(evaluation.test_set_version)}
                      </span>
                      <span className="ml-2 text-caption text-muted-foreground">
                        {evaluation.cases.length} case
                        {evaluation.cases.length === 1 ? "" : "s"}
                      </span>
                    </TableCell>
                    <TableCell>
                      <Link
                        to={`/runs/${encodeURIComponent(evaluation.target_resolution)}`}
                        className="font-mono text-caption underline decoration-dotted transition-colors duration-150 ease-(--ease) hover:text-foreground"
                      >
                        {shortId(evaluation.target_resolution)}
                      </Link>
                    </TableCell>
                    <TableCell className="text-caption">{aggregateLine(evaluation)}</TableCell>
                    <TableCell className="whitespace-nowrap">
                      {!isBaseline && (
                        <Button variant="outline" size="sm" asChild>
                          <Link
                            to={`/experiments/compare/${baseline.trace_id}/${evaluation.trace_id}`}
                          >
                            compare vs 📌 ▸
                          </Link>
                        </Button>
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Card>
      )}
      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Each evaluation pins its case-set version, judge, and target resolution —
        later edits never rewrite old results. <b>The metric set is a vector,
        declared per eval.</b>
      </p>
    </div>
  );
}

export function CompareScreen() {
  const { baseline = "", candidate = "" } = useParams();
  const [metric, setMetric] = useState<string | null>(null);
  const [regressionsOnly, setRegressionsOnly] = useState(false);

  const { data, error, loading } = useGate<{
    baseline: Evaluation;
    candidate: Evaluation;
    comparison: EvaluationComparison;
  }>(async () => {
    const evaluations = await gate.evaluations();
    const base = evaluations.find((item) => item.trace_id === baseline);
    const cand = evaluations.find((item) => item.trace_id === candidate);
    if (!base || !cand) throw new Error("evaluation is no longer on the bridge");
    const chosen = metric ?? base.metrics[0];
    const comparison = await gate.compareEvaluations(baseline, candidate, chosen);
    return { baseline: base, candidate: cand, comparison };
  }, [baseline, candidate, metric]);

  const regressions = data?.comparison.cases.filter(
    (movement) => movement.movement === "regressed",
  ).length;
  const shown = regressionsOnly
    ? data?.comparison.cases.filter((movement) => movement.movement === "regressed")
    : data?.comparison.cases;
  const caseById = new Map(
    (data?.baseline.cases ?? []).map((item) => [item.golden_id, item]),
  );
  const candidateById = new Map(
    (data?.candidate.cases ?? []).map((item) => [item.golden_id, item]),
  );

  return (
    <div className="screen flex flex-col gap-4 pb-(--screen-pad-bottom)">
      <ScreenHeader
        crumb={`Evaluate ▸ Experiments ▸ ${shortId(candidate)}`}
        title={`${shortId(baseline)} vs ${shortId(candidate)}`}
        right={
          <Button variant="outline" size="sm" asChild>
            <Link to="/experiments">← experiments</Link>
          </Button>
        }
      >
        {data && (
          <span className="flex gap-1">
            {data.baseline.metrics.map((candidateMetric) => (
              <Button
                key={candidateMetric}
                variant={
                  (metric ?? data.baseline.metrics[0]) === candidateMetric
                    ? "secondary"
                    : "ghost"
                }
                size="sm"
                onClick={() => setMetric(candidateMetric)}
              >
                {candidateMetric}
              </Button>
            ))}
          </span>
        )}
        {regressions !== undefined &&
          (regressions > 0 ? (
            /* polish (design review P2; make-interfaces-feel-better §12 +
               emil "buttons must feel responsive"): the toggle carries the
               app's press/focus physics, not a bare wrapper */
            <button
              className="cursor-pointer rounded-(--radius-pill) outline-none transition-transform duration-150 ease-(--ease) active:scale-[0.96] focus-visible:ring-2 focus-visible:ring-ring/50"
              onClick={() => setRegressionsOnly((value) => !value)}
            >
              <Badge color="red">
                {regressions} regression{regressions === 1 ? "" : "s"}
                {regressionsOnly ? " — showing only ✕" : " — show only"}
              </Badge>
            </button>
          ) : (
            <Badge color="green">no regressions</Badge>
          ))}
      </ScreenHeader>

      {loading && <div className="text-caption text-muted-foreground">Loading…</div>}
      {error && (
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">These two cannot be compared</b>
          <span className="mx-auto block max-w-prose text-caption">{error.message}</span>
        </div>
      )}

      {data && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-caption text-muted-foreground">
            <span>changed parameter:</span>
            <span className="rounded-(--radius-control) bg-secondary px-1.5 py-px font-mono text-micro">
              {data.comparison.changed_parameter.path}:{" "}
              {JSON.stringify(data.comparison.changed_parameter.before)} →{" "}
              {JSON.stringify(data.comparison.changed_parameter.after)}
            </span>
            <span className="text-micro">
              (a comparison refuses unless exactly one effective value differs)
            </span>
          </div>
          <Card className="overflow-hidden p-0">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Case</TableHead>
                  <TableHead>{shortId(baseline)} 📌 baseline</TableHead>
                  <TableHead>{shortId(candidate)}</TableHead>
                  <TableHead>Movement</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(shown ?? []).map((movement) => {
                  const baseCase = caseById.get(movement.golden_id);
                  const candCase = candidateById.get(movement.golden_id);
                  const cell = (passed: boolean) => (
                    <Badge color={passed ? "green" : "red"}>
                      {passed ? "pass" : "fail"}
                    </Badge>
                  );
                  return (
                    <TableRow key={movement.golden_id}>
                      <TableCell>
                        <span className="text-label">{baseCase?.question ?? "—"}</span>
                        <div className="font-mono text-micro text-muted-foreground">
                          {shortId(movement.golden_id)}
                        </div>
                      </TableCell>
                      <TableCell>
                        <Link
                          to={`/runs/${encodeURIComponent(baseCase?.target_resolution ?? "")}`}
                          className="flex items-center gap-2"
                        >
                          {cell(movement.before)}
                          <span
                            className="max-w-56 truncate text-micro text-muted-foreground"
                            title={baseCase?.actual_answer}
                          >
                            {baseCase?.actual_answer}
                          </span>
                        </Link>
                      </TableCell>
                      <TableCell>
                        <Link
                          to={`/runs/${encodeURIComponent(candCase?.target_resolution ?? "")}`}
                          className="flex items-center gap-2"
                        >
                          {cell(movement.after)}
                          <span
                            className="max-w-56 truncate text-micro text-muted-foreground"
                            title={candCase?.actual_answer}
                          >
                            {candCase?.actual_answer}
                          </span>
                        </Link>
                      </TableCell>
                      <TableCell>
                        <Badge
                          color={
                            movement.movement === "improved"
                              ? "green"
                              : movement.movement === "regressed"
                                ? "red"
                                : "gray"
                          }
                        >
                          {movement.movement}
                        </Badge>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </Card>
          <p className="max-w-prose text-micro text-pretty text-muted-foreground">
            Baseline pinned (📌); the dataset version and judge are pinned by both
            evaluations. Green improved, red regressed <i>for the selected metric</i>;
            click a cell for that column's run.
          </p>
        </>
      )}
    </div>
  );
}
