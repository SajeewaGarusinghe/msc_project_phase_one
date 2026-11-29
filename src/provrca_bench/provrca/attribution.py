"""Attribution, the first link of the decision chain (build guide P3 item 1; also arm D1).

A record's *claimed* writer is the service name it carries; its *sender* is the identity the
collector attached when the record arrived (FrameBench writes it as a ``sender`` column on every
record, clean and injected, test P2-T5). A record whose claim differs from its sender is
``ATTR_MISMATCH`` and rejected.

This module is the **only** reader of ``sender`` in ProvRCA. The matcher must not read it: if it
did, it would perform attribution a second time, and an arm with attribution switched off would
still be credited with attribution's effect (proposal §05, "each layer gets the credit it earns";
build-guide P2-T6).

Names are compared within one name space. Trace records claim a trace service name
(``frontendservice``) and their sender is one too; log records claim a container name
(``frontend``) and their sender is a container name. ``sender_map`` translates a sender identity
into the claim it entitles; on Track A it is the identity, on Track B it is a configured
pod-to-service table (P5), never a string heuristic.

Attribution **fails closed**. A sender the collector could not resolve (``UNATTRIBUTED``) entitles
no claim, not even the claim "UNATTRIBUTED"; when a ``sender_map`` is given, a sender absent from it
entitles none either. Both are ``ATTR_MISMATCH`` with their own detail (``sender_unattributed``,
``sender_unmapped``) beside the ordinary ``claim_not_sender``. An empty sender is a configuration
error (``MissingSender``), not a verdict. With no map (Track A) a sender entitles exactly its own
name, as before; ``UNATTRIBUTED`` never occurs on Track A data.
"""
from __future__ import annotations

from collections.abc import Mapping

import pandas as pd

SENDER = "sender"


class MissingSender(ValueError):
    """The case carries no sender attribute. A configuration error, not a verdict: A3 has no
    reason code for it, and FrameBench guarantees the column (P2-T5). Raised when the case is
    loaded for an arm that runs attribution, never part-way through a run."""


def require_sender(frame: pd.DataFrame, what: str) -> None:
    if SENDER not in frame.columns:
        raise MissingSender(f"{what} has no '{SENDER}' column; attribution cannot run")
    if frame[SENDER].isna().any() or (frame[SENDER].astype(str).str.strip() == "").any():
        raise MissingSender(f"{what} has records with an empty '{SENDER}'")


UNATTRIBUTED = "UNATTRIBUTED"

#: ``detail`` values of an ``ATTR_MISMATCH`` rejection; ``ACCEPTED`` ("") marks a record that passed.
ACCEPTED = ""
CLAIM_NOT_SENDER = "claim_not_sender"
SENDER_UNATTRIBUTED = "sender_unattributed"
SENDER_UNMAPPED = "sender_unmapped"


def _rejections(claimed: pd.Series, sender: pd.Series,
                sender_map: Mapping[str, str] | None) -> pd.Series:
    """Per record, why attribution rejects it, or ``ACCEPTED``. ``sender_map=None`` is the identity
    map; any map given (even an empty one) is closed: senders absent from it are rejected."""
    sender = sender.astype(str)
    if sender_map is None:
        entitled, unmapped = sender, pd.Series(False, index=sender.index)
    else:
        unmapped = ~sender.isin(set(sender_map))
        entitled = sender.map(lambda s: sender_map.get(s, ""))
    out = pd.Series(ACCEPTED, index=sender.index, dtype=object)
    out[(claimed.astype(str) != entitled).to_numpy()] = CLAIM_NOT_SENDER
    out[unmapped.to_numpy()] = SENDER_UNMAPPED
    out[(sender == UNATTRIBUTED).to_numpy()] = SENDER_UNATTRIBUTED
    return out


def span_rejections(spans: pd.DataFrame,
                    sender_map: Mapping[str, str] | None = None) -> pd.Series:
    """Per span: the ``ATTR_MISMATCH`` detail if its ``serviceName`` is not what its sender may
    claim, else ``ACCEPTED``."""
    require_sender(spans, "traces")
    return _rejections(spans["serviceName"], spans[SENDER], sender_map)


def log_rejections(logs: pd.DataFrame, sender_map: Mapping[str, str] | None = None) -> pd.Series:
    """Per log line: the ``ATTR_MISMATCH`` detail if its ``container_name`` is not what its sender
    may claim, else ``ACCEPTED``."""
    require_sender(logs, "logs")
    return _rejections(logs["container_name"], logs[SENDER], sender_map)


def rejected_spans(spans: pd.DataFrame, sender_map: Mapping[str, str] | None = None) -> pd.Series:
    """Boolean mask: True where a span's ``serviceName`` is not what its sender may claim."""
    return span_rejections(spans, sender_map) != ACCEPTED


def rejected_logs(logs: pd.DataFrame, sender_map: Mapping[str, str] | None = None) -> pd.Series:
    """Boolean mask: True where a log line's ``container_name`` is not what its sender may claim."""
    return log_rejections(logs, sender_map) != ACCEPTED


#: The outcome of a log line that passed attribution. No rule links a log line to a request
#: outcome (proposal §06, F1: "Unknown"), so it has no witness; decided 25 Nov (decisions log).
LOG_DETAIL = "no_log_rule"
