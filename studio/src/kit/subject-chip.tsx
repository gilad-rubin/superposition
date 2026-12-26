/*
 * SubjectChip — THE one rule for a decision subject's chip. C0 item 21
 * ("identities navigate as ONE rule"): a subject that IS a registered instance
 * links to its home (/k/{kind}/{subject}); a subject that is not an instance
 * renders as a plain, non-navigating chip. The rule lives here once — every
 * surface that shows a subject reuses this, so the navigate-when-known
 * behaviour can never drift between screens.
 *
 * (Named for the wire fields it takes — PendingWorkItem.subject /
 * subject_kind. Not "instance-*": the "one Instances component" contract grep
 * reserves that stem for instances.tsx. Not "identity-*": IdentityChip is
 * already the session authority chip.)
 *
 * The kind arrives as DATA on the projection (subject_kind), never as a
 * kind-name literal — this component is fully kind-generic.
 */

import { Link } from "react-router-dom";

import { Badge, type BadgeColor } from "@/components/ui/badge";

export function SubjectChip({
  kind,
  subject,
  color = "blue",
}: {
  /** The subject's registered instance kind, or null when it is not an
   * instance (then the chip is plain text, never a dead link). */
  kind: string | null;
  subject: string;
  color?: BadgeColor;
}) {
  if (kind === null) {
    return <Badge color={color}>{subject}</Badge>;
  }
  return (
    <Link
      to={`/k/${encodeURIComponent(kind)}/${encodeURIComponent(subject)}`}
      className="rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring"
      title={`open ${subject}`}
    >
      <Badge color={color} className="cursor-pointer hover:underline">
        {subject}
      </Badge>
    </Link>
  );
}
