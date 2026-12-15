"""combine_caps's last fallback when NO probed worker is reachable (#674, #679).

Pins the line:
    base = next((caps for worker, caps in probed if worker.is_primary), probed[0][1])

The fallback prefers the primary worker's caps over list order, and drops to
the first probed worker only when the primary was never probed. `version` is
used as the distinguishing field because combine_caps does not overwrite it
(LIVENESS_FIELDS, FEATURE_FLAGS and is_subarr_subgen are overwritten; the rest
of the dataclass, like version, comes straight from the chosen base).
"""

from __future__ import annotations

import dataclasses

from subarr.subgen_caps import combine_caps
from subarr.subgen_client import SubgenCapabilities
from subarr.subgen_workers import Worker

W1 = Worker("w1", "w1", "http://w1:9000")
PRIMARY = Worker("primary", "primary", "http://p:9000")
W2 = Worker("w2", "w2", "http://w2:9000")
W3 = Worker("w3", "w3", "http://w3:9000")


def _unreachable(version: str) -> SubgenCapabilities:
    return dataclasses.replace(SubgenCapabilities.unreachable("boom"), version=version)


def _reachable(version: str) -> SubgenCapabilities:
    return dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version=version,
    )


def test_no_reachable_base_is_primary_even_when_not_first():
    combined = combine_caps([(W1, _unreachable("w1-caps")), (PRIMARY, _unreachable("primary-caps"))])
    assert combined.version == "primary-caps"


def test_no_reachable_and_primary_unprobed_base_is_first_probed():
    combined = combine_caps(
        [
            (W1, _unreachable("w1-caps")),
            (PRIMARY, None),
            (W3, _unreachable("w3-caps")),
        ]
    )
    assert combined.version == "w1-caps"


def test_reachable_beats_unreachable_primary():
    combined = combine_caps([(PRIMARY, _unreachable("primary-caps")), (W2, _reachable("w2-caps"))])
    assert combined.version == "w2-caps"
