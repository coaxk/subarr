"""Tests for combined worker capabilities and caps JSON persistence (#674, #679)."""

from __future__ import annotations

import dataclasses
import json

from subarr.subgen_caps import (
    FEATURE_FLAGS,
    LIVENESS_FIELDS,
    caps_from_json,
    caps_to_json,
    combine_caps,
)
from subarr.subgen_client import SubgenCapabilities
from subarr.subgen_workers import Worker

PRIMARY = Worker("primary", "p", "http://p")
W2 = Worker("w2", "w2", "http://w2")
W3 = Worker("w3", "w3", "http://w3")


def _caps(**kw) -> SubgenCapabilities:
    kw.setdefault("version", "v")
    return dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        **kw,
    )


def test_single_entry_returns_same_object():
    caps = _caps()
    assert combine_caps([(PRIMARY, caps)]) is caps


def test_single_entry_none_is_unreachable():
    combined = combine_caps([(PRIMARY, None)])
    assert combined.reachable is False


def test_empty_sequence_is_unreachable():
    combined = combine_caps([])
    assert combined.reachable is False


def test_liveness_is_any():
    combined = combine_caps([(PRIMARY, _caps()), (W2, SubgenCapabilities.unreachable())])
    assert combined.reachable is True
    assert combined.has_queue is True
    assert combined.has_batch is True

    both_down = combine_caps(
        [
            (PRIMARY, SubgenCapabilities.unreachable()),
            (W2, SubgenCapabilities.unreachable()),
        ]
    )
    assert both_down.reachable is False
    assert both_down.has_queue is False
    assert both_down.has_batch is False


def test_feature_flag_all_over_probed():
    assert (
        combine_caps(
            [(PRIMARY, _caps(per_request_task=True)), (W2, _caps(per_request_task=False))]
        ).per_request_task
        is False
    )
    assert (
        combine_caps(
            [(PRIMARY, _caps(per_request_task=True)), (W2, _caps(per_request_task=True))]
        ).per_request_task
        is True
    )
    assert (
        combine_caps(
            [(PRIMARY, _caps(per_request_task=False)), (W2, _caps(per_request_task=False))]
        ).per_request_task
        is False
    )


def test_unprobed_worker_excluded_from_all():
    combined = combine_caps([(PRIMARY, _caps(per_request_task=True)), (W2, None)])
    assert combined.per_request_task is True


def test_unreachable_probed_worker_excluded_from_all():
    combined = combine_caps([(PRIMARY, _caps(per_request_task=True)), (W2, SubgenCapabilities.unreachable())])
    assert combined.per_request_task is True


def test_all_probed_unreachable_flags_come_from_base():
    primary_caps = dataclasses.replace(SubgenCapabilities.unreachable(), per_request_task=True)
    combined = combine_caps([(PRIMARY, primary_caps), (W2, SubgenCapabilities.unreachable())])
    assert combined.reachable is False
    assert combined.per_request_task is True


def test_none_probed_is_unreachable():
    combined = combine_caps([(PRIMARY, None), (W2, None)])
    assert combined.reachable is False


def test_identity_from_primary_even_if_listed_second():
    combined = combine_caps([(W2, _caps(version="b")), (PRIMARY, _caps(version="a"))])
    assert combined.version == "a"


def test_identity_falls_back_to_first_probed_when_primary_unprobed():
    combined = combine_caps(
        [
            (PRIMARY, None),
            (W2, _caps(version="b")),
            (W3, _caps(version="c")),
        ]
    )
    assert combined.version == "b"


def test_concurrent_transcriptions_from_base_not_summed():
    combined = combine_caps(
        [
            (PRIMARY, _caps(concurrent_transcriptions=2, runtime_models=("primary-model",))),
            (W2, _caps(concurrent_transcriptions=3, runtime_models=("other-model",))),
        ]
    )
    assert combined.concurrent_transcriptions == 2
    assert combined.runtime_models == ("primary-model",)


def test_queue_cancel_is_all():
    combined = combine_caps([(PRIMARY, _caps(queue_cancel=True)), (W2, _caps(queue_cancel=False))])
    assert combined.queue_cancel is False


def test_is_subarr_subgen_is_all_over_live():
    combined = combine_caps([(PRIMARY, _caps(is_subarr_subgen=True)), (W2, _caps(is_subarr_subgen=False))])
    assert combined.is_subarr_subgen is False


def test_every_bool_field_is_classified():
    bool_fields = {field.name for field in dataclasses.fields(SubgenCapabilities) if field.type == "bool"}
    assert bool_fields == set(FEATURE_FLAGS) | set(LIVENESS_FIELDS) | {"is_subarr_subgen"}


def test_caps_json_roundtrip_all_fields():
    caps = _caps(
        preferred_audio_languages=("en", None),
        preferred_audio_languages_unreadable=("xx",),
        runtime_models=("turbo",),
        skip_audio_languages=("ja",),
        concurrent_transcriptions=2,
        stable_ts=True,
    )
    restored = caps_from_json(caps_to_json(caps))
    assert restored == caps
    assert restored is not None
    assert isinstance(restored.preferred_audio_languages, tuple)
    assert isinstance(restored.preferred_audio_languages_unreadable, tuple)
    assert isinstance(restored.runtime_models, tuple)
    assert isinstance(restored.skip_audio_languages, tuple)


def test_caps_from_json_garbage_is_none():
    for raw in ("{", "[]", "", "null", '{"reachable": true}'):
        assert caps_from_json(raw) is None


def test_caps_from_json_ignores_unknown_key():
    caps = _caps()
    # Unknown key FIRST so the parser must keep reading the fields after it.
    payload = {"not_a_real_field": "ignored", **dataclasses.asdict(caps)}
    assert caps_from_json(json.dumps(payload)) == caps
