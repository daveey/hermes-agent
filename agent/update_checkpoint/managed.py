"""Managed-worker bootstrap/control adapter for the existing CP update-step owner."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from agent.update_checkpoint.owner import CheckpointOwner


def validate_spec(spec: Any) -> dict:
    if (type(spec) is not dict or set(spec) != {'identity', 'original_request', 'update_id', 'dispatch_id'}
            or type(spec['identity']) is not dict
            or set(spec['identity']) != {'session_id', 'admission_id', 'holder', 'epoch', 'generation'}
            or type(spec['original_request']) is not dict
            or not isinstance(spec['update_id'], str) or not spec['update_id']
            or (spec['dispatch_id'] is not None and
                (not isinstance(spec['dispatch_id'], str) or not spec['dispatch_id']))):
        raise ValueError('invalid_update_checkpoint_spec')
    return deepcopy(spec)


class ManagedCheckpoint:
    """No scheduler or replacement authority: daemon supplies CP identity, CP grants dispatch."""

    def __init__(self, agent, frame, channel, transport):
        self.agent, self.channel = agent, channel
        self.spec = validate_spec(frame['update_checkpoint_v1'])
        scope = frame['scope']
        identity = self.spec['identity']
        if any(identity[key] != scope[key] for key in ('session_id', 'epoch', 'generation')):
            raise ValueError('update_checkpoint_scope_mismatch')
        self.owner = CheckpointOwner(transport, identity, self.spec['original_request'])
        self.enabled = True
        self.timer = None
        agent._update_checkpoint_enabled = True

    def pause(self):
        armed = self.owner.arm(self.agent, update_id=self.spec['update_id'],
                               task_id=self.spec['identity']['session_id'], enabled=self.enabled)
        if armed and self.timer is None:
            from agent.periodic_scheduler import schedule
            self.timer = schedule(self.refresh, 20)
        return armed

    def refresh(self):
        if self.enabled and not self.owner.refresh():
            self.disable()

    def close(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def disable(self):
        self.close()
        self.enabled = False
        self.agent._update_checkpoint_enabled = False
        self.agent._update_pause_request = None

    def run(self, ordinary):
        dispatch = self.spec['dispatch_id']
        if dispatch is None:
            return ordinary()
        acquired = self.owner._call('acquire')
        if acquired.get('acquired') is not True:
            return None
        # No new user input or conversation preparation on replacement.
        return self.owner.resume(self.agent, dispatch_id=dispatch, enabled=self.enabled)
