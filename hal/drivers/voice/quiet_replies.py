"""Temporary, reversible local preference for suppressing spoken replies.

The marker affects speech only; it does not mute the system speaker, music,
video or non-verbal cues. Removing it restores the prior speech behavior.
"""
from pathlib import Path

QUIET_REPLIES_MARKER = Path.home() / '.local/state/lamp/quiet-replies'


def speech_suppressed():
    return QUIET_REPLIES_MARKER.is_file()
