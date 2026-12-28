import json
import time
from hal.drivers.voice.tuner_command import route

def test_assembled_commands(tmp_path):
    state=tmp_path/"lamp-tuner.json"
    inbox=tmp_path/"lamp-tuner-request.json"
    state.write_text(json.dumps(dict(stamp=time.monotonic(),audio=True)))
    for text in ["Hey, lampy. Tuner.", "Lampy tuner.", "Llampy tuner", "Llampy stop tuning"]:
        assert not route(text,addressed=False,video_active=lambda:False,directory=tmp_path)
        assert not route(text,addressed=True,video_active=lambda:True,directory=tmp_path)
        assert route(text,addressed=True,video_active=lambda:False,directory=tmp_path)
        event=json.loads(inbox.read_text())
        assert event["command"][0]==("stop" if "stop" in text else "start")
        assert event["source"]=="voice"
        inbox.unlink()
    for text in ["Malpy tuner","Mapy tuner","Is my tuner working?","Lampy tuner recommendations"]:
        assert not route(text,addressed=True,video_active=lambda:False,directory=tmp_path)
    state.write_text(json.dumps(dict(stamp=time.monotonic()-10,audio=True)))
    assert not route("Lampy tuner.",addressed=True,video_active=lambda:False,directory=tmp_path)
    assert not inbox.exists()
