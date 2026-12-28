"""BlazeFace short range, executed only in the private motor detector child."""
import json
import math
import os
from pathlib import Path
import socket
import sys

from motor_yunet import receive, SHAPE, SIZE

# Two stride-8 and six stride-16 anchors at each cell, in LiteRT output order.
ANCHORS = [((x+.5)*stride, (y+.5)*stride) for stride,k in ((8,2),(16,6))
           for y in range(128//stride) for x in range(128//stride) for _ in range(k)]


def overlaps(a,b):
    dx=min(a[0]+a[2],b[0]+b[2])-max(a[0],b[0])
    dy=min(a[1]+a[3],b[1]+b[3])-max(a[1],b[1])
    return dx>0 and dy>0 and dx*dy>.3*(a[2]*a[3]+b[2]*b[3]-dx*dy)


def decode(boxes, logits, left, top, threshold):
    import numpy as np
    if not np.isfinite(logits).all() or not np.isfinite(boxes[:,:4]).all():
        raise ValueError('Invalid detector output')
    picks=np.flatnonzero(logits>=math.log(threshold/(1-threshold)))
    if len(picks)>128:
        raise ValueError('Ambiguous detector output')
    pending=[]
    for i in picks:
        ax,ay=ANCHORS[i]
        dx,dy,w,h=map(float,boxes[i,:4])
        if w>0 and h>0:
            pending.append([ax+dx-w/2-left,ay+dy-h/2-top,w,h,1/(1+math.exp(-float(logits[i])))])
    pending.sort(key=lambda row:-row[4])
    result=[]
    while pending:
        seed=pending[0]
        group,remaining=[seed],[]
        for row in pending[1:]:
            (group if overlaps(seed,row) else remaining).append(row)
        weight=sum(row[4] for row in group)
        result.append([sum(row[j]*row[4] for row in group)/weight for j in range(4)]+[seed[4]])
        pending=remaining
    return result


class Blaze:
    def __init__(self, folder, threshold):
        import numpy as np
        sys.path.insert(0,str(folder))
        from ai_edge_litert.interpreter import Interpreter
        self.model=Interpreter(model_path=str(folder/'blaze.tflite'),num_threads=1)
        self.model.allocate_tensors()
        inp,=self.model.get_input_details()
        self.outputs={tuple(t['shape']):t['index'] for t in self.model.get_output_details()}
        if tuple(inp['shape'])!=(1,128,128,3) or set(self.outputs)!={(1,896,16),(1,896,1)}:
            raise ValueError('Unexpected BlazeFace tensor shapes')
        self.input=inp['index']
        self.batch=np.empty((1,128,128,3),np.float32)
        self.threshold=float(threshold)

    def detect(self,image):
        h,w=image.shape[:2]
        left,top=(128-w)//2,(128-h)//2
        self.batch.fill(-1.)
        target=self.batch[0,top:top+h,left:left+w]
        target[:]=image[:,:,::-1]
        target/=127.5
        target-=1.
        self.model.set_tensor(self.input,self.batch)
        self.model.invoke()
        return decode(self.model.get_tensor(self.outputs[1,896,16])[0],
                      self.model.get_tensor(self.outputs[1,896,1])[0,:,0],left,top,self.threshold)


def serve(fd, folder, threshold):
    if sys.platform.startswith('linux'):
        os.nice(8)
    import numpy as np
    model=Blaze(Path(folder),threshold)
    with socket.socket(fileno=int(fd)) as channel:
        channel.sendall(b'R')
        while True:
            w,h=SHAPE.unpack(receive(channel, SHAPE.size))
            if not (0<w<=128 and 0<h<=128):
                raise ValueError('Invalid input size')
            image=np.frombuffer(receive(channel,w*h*3),dtype=np.uint8).reshape(h,w,3)
            result=json.dumps(model.detect(image),allow_nan=False).encode()
            channel.sendall(SIZE.pack(len(result))+result)


if __name__=='__main__':
    try:
        serve(*sys.argv[1:])
    except (EOFError,BrokenPipeError,ConnectionResetError):
        pass
