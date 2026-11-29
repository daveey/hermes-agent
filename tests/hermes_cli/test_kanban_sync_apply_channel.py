"""Exercise real socket backpressure/EOF, not just mocked acknowledgements."""
import socket

import pytest

from hermes_cli.kanban_sync_apply_channel import Channel


def test_send_to_stuck_reader_obeys_owner_stop():
    parent, peer = socket.socketpair()
    calls = 0

    class Stopped(Exception):
        pass

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls >= 5:
            raise Stopped

    channel = Channel(parent, checkpoint=checkpoint)
    try:
        with pytest.raises(Stopped):
            channel.send('x' * 1000000)
    finally:
        channel.close()
        peer.close()
    assert calls == 5


def test_partial_header_cannot_hide_child_death():
    parent, peer = socket.socketpair()
    channel = Channel(parent)
    try:
        peer.sendall(b'\x00\x00')
        peer.close()
        with pytest.raises(EOFError, match='closed'):
            channel.recv()
    finally:
        channel.close()
        peer.close()


def test_channel_deadline_is_not_an_unbounded_poll():
    parent, peer = socket.socketpair()
    channel = Channel(parent, timeout=0)
    try:
        with pytest.raises(TimeoutError, match='deadline'):
            channel.recv()
    finally:
        channel.close()
        peer.close()
