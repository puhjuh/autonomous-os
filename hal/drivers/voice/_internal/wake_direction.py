"""Local, short-lived, acknowledged call signal for the attended yaw controller.

No audio or transcript is written. The file lives only in the user's runtime
directory and contains a capture token and monotonic acknowledgement time.
"""
import json
import os
from pathlib import Path
import re
import tempfile
import time

PHRASES = ('hey lampy', 'hi lampy', 'lampy')


def is_lampy_call(text):
    # Only a sentence-opening address, not a mention of Lampy mid-sentence.
    if not isinstance(text,str):return False
    for sentence in re.split(r'[.!?]+',text):
        normalized=' '.join(re.findall(r'\w+',sentence.casefold()))
        if any(normalized==p or normalized.startswith(p+' ') for p in PHRASES):
            return True
    return False


def is_exact_lampy_call(text):
    """A bare named call can be acted on at the visual partial wake gate."""
    return isinstance(text,str) and " ".join(re.findall(r"\w+",text.casefold())) in PHRASES


def event_path():
    return Path('/run/user')/str(os.getuid())/'lamp-confirmed-voice-call.json'


def publish(capture_id, text, *, allow, path=None, clock=time.monotonic):
    if not is_lampy_call(text):
        return False
    return _publish(capture_id,allow=allow,path=path,clock=clock)


def publish_local_wake(capture_id, *, allow, path=None, clock=time.monotonic):
    """Only the local detector's already-authorized keyword-hit path calls this."""
    return _publish(capture_id,allow=allow,path=path,clock=clock)


def _publish(capture_id, *, allow, path, clock):
    if allow is not True or not isinstance(capture_id,str) or not capture_id:
        return False
    target=Path(path) if path is not None else event_path()
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',dir=target.parent,prefix='.lamp-wake-',delete=False) as f:
            tmp=Path(f.name)
            json.dump({'id':capture_id,'confirmed_monotonic':clock()},f)
        os.replace(tmp,target)
        return True
    except OSError:
        return False
    finally:
        if tmp is not None:
            try:tmp.unlink(missing_ok=True)
            except OSError:pass
