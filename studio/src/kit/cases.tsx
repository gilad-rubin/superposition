/*
 * TestSetCases — THE one implementation of the gated case-set surface
 * (U14 Datasets: the version strip is the
 * Versions tab's job; here the case table + the gated lifecycle).
 *
 * The wave-7 lifecycle, live: cases arrive PROPOSED (agents can only
 * propose — those park as decisions and render as DecisionCards here and
 * in Pending); admitting cut an immutable version; retiring REQUIRES a
 * reason and is selection-first — retiring against a moved case set
 * refuses. Both writes ride EXISTING gate verbs.
 */

import { useState } from "react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { DecisionCard } from "@/kit/decision-card";
import { RefusalEnvelope } from "@/kit/refusal";
import { gate, GateRefusalError } from "@/lib/gate";
import { shortId } from "@/lib/format";
import type {
  Golden,
  PendingWorkItem,
  RefusalContext,
  TestSetVersion,
} from "@/lib/records";
import { useGate } from "@/lib/use-gate";
import type { WidgetSize } from "@/kit/widget";

interface Loaded {
  testSet: TestSetVersion;
  proposals: PendingWorkItem[];
}

export function TestSetCases({
  kind,
  name,
  size,
}: {
  kind: string;
  name: string;
  size: WidgetSize;
}) {
  const address = `${kind}/${name}`;
  const { data, error, loading, reload } = useGate<Loaded>(async () => {
    const version = await gate.resolve(address);
    const [testSet, pending] = await Promise.all([
      gate.testSet(version.id),
      gate.pending(),
    ]);
    return {
      testSet,
      proposals: pending.filter(
        (item) => item.kind === "test-sets.admit-golden" && item.subject === name,
      ),
    };
  }, [address]);

  if (loading) return <div className="text-caption text-muted-foreground">Loading…</div>;
  if (error) return <div className="text-caption text-destructive">{error.message}</div>;
  if (!data) return null;
  const { testSet, proposals } = data;

  if (size === "S") {
    return (
      <div className="flex items-baseline gap-2">
        <span className="text-label">Cases</span>
        <b className="font-extrabold">{testSet.goldens.length}</b>
        {proposals.length > 0 && (
          <Badge color="orange">{proposals.length} proposed</Badge>
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3.5">
      {testSet.goldens.length === 0 ? (
        <div className="rounded-(--radius-card) border border-dashed p-[30px] text-center text-muted-foreground">
          <b className="block text-foreground">No admitted cases yet</b>
          <span className="text-caption">
            Cases arrive proposed — from chats, runs, or agents — and a person
            admits or retires each one. Every decision cuts an immutable version.
          </span>
        </div>
      ) : (
        <Card className="overflow-hidden p-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Question · case</TableHead>
                <TableHead>Expected</TableHead>
                <TableHead>Origin</TableHead>
                <TableHead>Proposed by</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {testSet.goldens.map((golden) => (
                <CaseRow
                  key={golden.id}
                  instance={name}
                  kind={kind}
                  versionId={testSet.version.id}
                  golden={golden}
                  onRetired={reload}
                />
              ))}
            </TableBody>
          </Table>
        </Card>
      )}

      {proposals.length > 0 && (
        <section className="flex flex-col gap-2">
          <div className="text-micro font-bold uppercase tracking-[0.05em] text-muted-foreground">
            Proposed — waiting on a person
          </div>
          {proposals.map((item, index) => (
            <DecisionCard
              key={item.ref}
              item={item}
              size="M"
              onApplied={reload}
              emphasis={index === 0 ? "primary" : "outline"}
            />
          ))}
        </section>
      )}

      <p className="max-w-prose text-micro text-pretty text-muted-foreground">
        Agents can only land cases as <b>proposed</b>; admitting is human.
        Retiring requires a reason and pins this exact version — a set that has
        since moved refuses. Evaluations pin the version they ran on; later
        decisions never rewrite old results.
      </p>
    </div>
  );
}

function CaseRow({
  instance,
  kind,
  versionId,
  golden,
  onRetired,
}: {
  instance: string;
  kind: string;
  versionId: string;
  golden: Golden;
  onRetired: () => void;
}) {
  const [retiring, setRetiring] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<RefusalContext | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  async function retire() {
    const normalized = reason.trim();
    if (!normalized) {
      setFailure("A reason is required because the retirement records it.");
      return;
    }
    setBusy(true);
    setRefusal(null);
    setFailure(null);
    try {
      await gate.retireGolden(instance, golden.id, normalized, {
        kind,
        name: instance,
        version: versionId,
      });
      onRetired();
    } catch (caught) {
      if (caught instanceof GateRefusalError) setRefusal(caught.context);
      else setFailure(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  }

  return (
    <TableRow>
      <TableCell>
        <span className="text-label">{golden.question}</span>
        <div className="font-mono text-micro text-muted-foreground">
          {shortId(golden.id)}
        </div>
      </TableCell>
      <TableCell className="max-w-72">
        <span className="block truncate text-caption" title={golden.expected_answer}>
          {golden.expected_answer}
        </span>
      </TableCell>
      {/* polish (make-interfaces-feel-better §10): the origin pin is one
          non-wrapping token — the arrow never orphans onto its own line */}
      <TableCell className="whitespace-nowrap text-caption">
        {golden.origin.kind}
        {" · "}
        <Link
          to={`/runs/${encodeURIComponent(golden.answer_resolution)}`}
          className="font-mono text-micro underline decoration-dotted transition-colors duration-150 ease-(--ease) hover:text-foreground"
          title={golden.answer_resolution}
        >
          {shortId(golden.answer_resolution)}&nbsp;▸
        </Link>
      </TableCell>
      <TableCell className="font-mono text-caption">
        {shortId(golden.proposing_actor)}
      </TableCell>
      <TableCell>
        {retiring ? (
          <div className="flex flex-col gap-1.5">
            <Input
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              placeholder="why? — recorded on the retirement"
              className="h-7 w-56"
            />
            <span className="flex gap-1.5">
              <Button
                variant="outline"
                size="sm"
                disabled={busy || reason.trim().length === 0}
                onClick={() => void retire()}
              >
                {busy ? "Retiring…" : "Retire"}
              </Button>
              <Button variant="ghost" size="sm" onClick={() => setRetiring(false)}>
                cancel
              </Button>
            </span>
            {refusal && <RefusalEnvelope context={refusal} />}
            {failure && <span className="text-micro text-destructive">{failure}</span>}
          </div>
        ) : (
          <Button variant="ghost" size="sm" onClick={() => setRetiring(true)}>
            Retire…
          </Button>
        )}
      </TableCell>
    </TableRow>
  );
}
