"""Static witness for notebook-facing discovery and typed receipts.

This is deliberately shaped like two notebook cells: select an instance and
inspect its discovery metadata, then inspect a typed pending proposal. It is
checked by mypy; it is not an executable integration test.
"""

from collections.abc import Mapping
from typing import assert_type

import sp
from projects.handbook_demo.client import HandbookSession


def instance_cells(maya: HandbookSession) -> None:
    kb = maya.instances.select("knowledge-base/desk-kb")
    assert_type(kb, sp.InstanceHandle)
    scoped_kb = maya.at(sp.ROOT).instances.select("knowledge-base/desk-kb")
    assert_type(scoped_kb, sp.InstanceHandle)
    assert_type(kb.doors, Mapping[str, sp.DoorPointer])
    assert_type(kb.doors["ingest"].runnable, str)


def proposal_cell(maya: HandbookSession, decision_id: str) -> None:
    assert_type(
        maya.pending(),
        list[sp.KnownPending[sp.KnownProposal] | sp.UnknownPending],
    )
    decision = maya.decision(decision_id)
    if isinstance(decision.proposal, sp.UploadProposal):
        assert_type(decision.proposal, sp.UploadProposal)
        assert_type(decision.proposal.run.trace_id, str)
        assert_type(
            decision.proposal.option_indexes["replace"].vector_count,
            int,
        )
    if isinstance(decision.application, sp.UploadReceipt):
        assert_type(decision.application, sp.UploadReceipt)
        assert_type(decision.application.upload, str)
        assert_type(decision.application.to_manifest, str)
