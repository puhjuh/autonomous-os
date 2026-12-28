"""Local tuner commands on the assembled, authorized voice turn only."""
import json
import os
from pathlib import Path
import re
import time

RUNTIME=Path('/run/user')/str(os.getuid())

def command(text,addressed=False):
    words = ' '.join(re.findall('[a-z]+',text.lower()))
    if addressed and words in ('tuner','tuner please'):
        return 'start'
    if re.fullmatch(r'(?:(?:hey )?(?:lampy|llampy|lampee|lampi) )?(?:please )?(?:stop tuning|stop (?:the )?(?:guitar )?tuner|exit tuner)(?: please)?',words):
        return 'stop'
    if re.fullmatch(r'(?:(?:hey )?(?:lampy|llampy|lampee|lampi) )?(?:please )?(?:can you )?(?:help me tune(?: (?:my |the )?guitar)?|tune (?:my |the )?guitar|(?:start |open |enable )?(?:the )?guitar tuner|(?:hey )?(?:llampy|lampy|lampee|lampi) tuner|tuner mode)(?: please)?',words):
        return 'start'
    return ''


def route(text, *, addressed, video_active, directory=RUNTIME):
    if not addressed or not text:
        return False
    action=command(text,True)
    if not action:
        return False
    try:
        now=time.monotonic()
        state=json.loads((directory/'lamp-tuner.json').read_bytes())
        if not 0<=now-state['stamp']<2 or not state.get('audio') or video_active():
            return False
        request=directory/'lamp-tuner-request.json'
        tmp=request.with_suffix('.voice.tmp')
        tmp.write_text(json.dumps(dict(command=[action,now],source='voice')))
        tmp.replace(request)
        return True
    except Exception:
        # Failure of an optional display or tuner cannot break normal voice dispatch.
        return False
