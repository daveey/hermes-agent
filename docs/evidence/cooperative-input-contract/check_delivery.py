#!/usr/bin/env python3
"""SYNTHETIC sequential contract model. NO runtime, CP, sockets or fsync."""
import copy
import hashlib
import json
import unittest
from pathlib import Path


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class Delivery:
    """One process/task; represents contract states, NOT production behavior."""
    def __init__(self):
        self.claimed = False
        self.prepared = False
        self.exclusion = False
        self.started = False
        self.arm_pending = False
        self.armed = False
        self.returned = False
        self.drained = False
        self.terminal = None
        self.calls = 0
        self.alive = True
        self.journal_ok = True
        self.task_taken = False

    def claim(self):
        if self.prepared or self.claimed:
            return False
        self.claimed = self.exclusion = True
        return True

    def prepare(self):
        if self.exclusion:
            return False
        self.prepared = True
        return True

    def start(self):
        if not self.claimed or self.prepared or not self.alive or self.terminal:
            return False
        self.started = True
        return True

    def reserve_arm(self):
        if not self.started or self.terminal or self.arm_pending or self.armed or not self.journal_ok or not self.alive:
            return False
        self.arm_pending = True
        return True

    def arm_durable(self):
        if not self.arm_pending or not self.journal_ok:
            return False
        self.arm_pending = False
        self.armed = True
        return True

    def invoke(self):
        if not self.armed or self.task_taken or not self.alive or not self.journal_ok or self.terminal:
            return False
        self.task_taken = True
        self.calls += 1
        return True

    def refuse(self):
        if not self.claimed or self.arm_pending or self.armed or self.terminal or not self.journal_ok or not self.alive:
            return False
        self.terminal = 'refused'
        return True

    def complete(self):
        if not self.returned or not self.drained or not self.armed or self.calls != 1 or self.terminal or not self.alive or not self.journal_ok:
            return False
        self.terminal = 'delivered'
        return True

    def finish(self):
        if not self.terminal or not self.alive or not self.journal_ok:
            return False
        self.exclusion = False
        return True


def validate_chain(events):
    previous = None
    for seq, event in enumerate(events, 1):
        assert set(event) == {'sequence', 'previous_digest', 'event', 'event_digest'}
        assert type(event['sequence']) is int and event['sequence'] == seq
        assert event['previous_digest'] == previous
        assert event['event_digest'] == digest({k: v for k, v in event.items() if k != 'event_digest'})
        previous = event['event_digest']


def chain():
    result = []
    for seq, kind in enumerate(('intent', 'started_observed', 'effect_armed', 'call_returned', 'terminal'), 1):
        event = {'sequence': seq, 'previous_digest': result[-1]['event_digest'] if result else None, 'event': {'kind': kind}}
        event['event_digest'] = digest(event)
        result.append(event)
    return result


class ModelTests(unittest.TestCase):
    def test_claim_first_blocks_prepare_after_any_age(self):
        d = Delivery(); self.assertTrue(d.claim())
        for age in (0, 1000000, 9223372036854775807):
            self.assertFalse(d.prepare(), age)

    def test_prepare_first_blocks_claim(self):
        d = Delivery(); self.assertTrue(d.prepare()); self.assertFalse(d.claim())

    def test_claim_reply_loss_retains_exclusion(self):
        d = Delivery(); d.claim(); self.assertFalse(d.claim()); self.assertTrue(d.exclusion); self.assertEqual(d.calls, 0)

    def test_refuse_before_started(self):
        d = Delivery(); d.claim(); self.assertTrue(d.refuse()); self.assertFalse(d.reserve_arm()); self.assertTrue(d.finish()); self.assertTrue(d.prepare())

    def test_refuse_after_started_before_arm(self):
        d = Delivery(); d.claim(); d.start(); self.assertTrue(d.refuse()); self.assertFalse(d.reserve_arm())

    def test_pending_arm_excludes_refusal(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); self.assertFalse(d.refuse()); self.assertFalse(d.prepare())

    def test_pending_arm_failed_durability_does_not_call(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.journal_ok = False
        self.assertFalse(d.arm_durable()); self.assertFalse(d.invoke()); self.assertFalse(d.refuse()); self.assertTrue(d.exclusion)

    def test_durable_arm_before_call_is_not_never_armed(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable(); self.assertFalse(d.refuse()); self.assertFalse(d.prepare())

    def test_only_single_live_task_invokes(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable()
        self.assertTrue(d.invoke()); self.assertFalse(d.invoke()); self.assertEqual(d.calls, 1)

    def test_return_is_not_drain(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable(); d.invoke(); d.returned = True
        self.assertFalse(d.complete()); self.assertFalse(d.finish()); self.assertFalse(d.prepare())

    def test_complete_drain_then_terminal_then_finish(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable(); d.invoke(); d.returned = d.drained = True
        self.assertTrue(d.complete()); self.assertFalse(d.prepare()); self.assertTrue(d.finish()); self.assertTrue(d.prepare())

    def test_lost_finish_ack_never_calls_again(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable(); d.invoke(); d.returned = d.drained = True; d.complete(); d.finish()
        self.assertTrue(d.finish()); self.assertFalse(d.invoke()); self.assertEqual(d.calls, 1)

    def test_death_never_clears_exclusion(self):
        d = Delivery(); d.claim(); d.alive = False
        self.assertFalse(d.start()); self.assertFalse(d.refuse()); self.assertFalse(d.finish()); self.assertFalse(d.prepare())

    def test_post_arm_ambiguous_return_keeps_debt(self):
        d = Delivery(); d.claim(); d.start(); d.reserve_arm(); d.arm_durable(); d.invoke()
        self.assertFalse(d.complete()); self.assertFalse(d.refuse()); self.assertFalse(d.prepare())

    def test_corrupt_journal_refuses_all_progress(self):
        d = Delivery(); d.claim(); d.start(); d.journal_ok = False
        self.assertFalse(d.reserve_arm()); self.assertFalse(d.refuse()); self.assertFalse(d.finish())

    def test_closed_chain_valid(self):
        validate_chain(chain())

    def test_changed_event_refuses(self):
        events = chain(); events[2]['event']['kind'] = 'terminal'
        with self.assertRaises(AssertionError): validate_chain(events)

    def test_chain_gap_refuses(self):
        events = chain(); events.pop(2)
        with self.assertRaises(AssertionError): validate_chain(events)

    def test_extra_field_refuses(self):
        events = chain(); events[0]['extra'] = True
        with self.assertRaises(AssertionError): validate_chain(events)

    def test_bool_sequence_refuses(self):
        events = chain(); events[0]['sequence'] = True
        with self.assertRaises(AssertionError): validate_chain(events)

    def test_settlement_nonrecursive_projection(self):
        settlement = {'schema': 'input_effect_settlement_v1', 'delivery': {'example': 'synthetic-only'}, 'local_journal_id': '00000000-0000-4000-8000-000000000001', 'terminal_sequence': 5, 'outcome': 'delivered', 'effect_state': 'completed', 'delivery_tombstoned': True}
        event = {'kind': 'terminal', 'settlement': settlement}
        self.assertNotEqual(digest(settlement), digest(event))
        self.assertNotIn('event_digest', settlement)

    def test_document_prints_exact_local_types(self):
        doc = (Path(__file__).parents[2] / 'cooperative-update-consumer-v1.md').read_text()
        for token in ('InputEffectEventV1={', 'InputEffectTargetV1={', 'InputEffectDrainV1={', 'kind:"call_returned"', 'kind:"terminal"', '9d2108437dd44ad48751cc0a99d0d56f432c01fe', 'no_pending_control_or_handoff:true'):
            self.assertIn(token, doc)


if __name__ == '__main__':
    print('MODEL ONLY: no runtime imports, socket, CP/PG, journal/fsync, genuine prompt or provider proof', flush=True)
    unittest.main(verbosity=2)
