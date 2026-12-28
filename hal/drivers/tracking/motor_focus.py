"""Full field BlazeFace sampling. Only the distance calibration uses a center crop."""


def _scan(engine, frame):
    rows,scale=engine.detect(frame)
    if scale!=1.:
        raise ValueError('Expected original camera coordinates')
    return rows


def _targets(engine, frame):
    # Apply FacePlan's confidence floor before counting competitors. A
    # weak row cannot command motion or veto another view's usable target.
    return [row for row in _scan(engine,frame) if .50<=row[4]<=1.]


def _same_box(a,b):
    """Only merge tightly colocated detections from different overlapping views."""
    x,y,w,h,_=a
    u,v,r,s,_=b
    dx=min(x+w,u+r)-max(x,u)
    dy=min(y+h,v+s)-max(y,v)
    return (dx>0 and dy>0 and dx*dy>=.45*(w*h+r*s-dx*dy)
            and abs(x+w/2-u-r/2)<=.25*min(w,r)
            and abs(y+h/2-v-s/2)<=.25*min(h,s))


def detect(engine, frame, captured, hint, center):
    """Scan the same instant at both edges. Project to the original pixel grid."""
    if center:
        return _calibration(engine,frame)
    height,width=frame.shape[:2]
    # Two equal fields instead of a downsampled overview and a zoom which
    # depends on the OS tracker. At 1280x720 each covers 854x720 with 428
    # pixels of overlap. No previous capture, hint or center lock needed.
    span=min(width,max(height,(2*width+2)//3))
    if span==width:
        rows=_targets(engine,frame)
        return rows,('multiple' if len(rows)>1 else 'full')
    offset=width-span
    left=_targets(engine,frame[:,:span])
    right=[[x+offset,y,w,h,q] for x,y,w,h,q in _targets(engine,frame[:,offset:])]
    if len(left)>1 or len(right)>1:
        return left+right,'multiple'
    # An internal tile boundary must never turn a partial box into a
    # valid face. Real outer-frame clipping is checked again by HAL.
    a=left[0] if left else None
    b=right[0] if right else None
    if a and b and not _same_box(a,b):
        return [a,b],'multiple'
    complete=[]
    if a and a[0]+a[2]<span:complete.append(a)
    if b and b[0]>offset:complete.append(b)
    if len(complete)==2:
        # Fuse only when both boxes are valid inside the physical frame.
        # Avoid averaging a clipped box into view or inventing confidence.
        valid=[p for p in complete if 0<p[0]<p[0]+p[2]<width and 0<p[1]<p[1]+p[3]<height]
        if len(valid)==2:
            total=a[4]+b[4]
            return [[(x*a[4]+y*b[4])/total for x,y in zip(a[:4],b[:4])]
                    +[max(a[4],b[4])]],'wide'
        complete=valid
    return complete,'wide'


def _calibration(engine,frame):
    # Preserve the exact calibrated center window and whole-image check.
    height,width=frame.shape[:2]
    full=_scan(engine,frame)
    if len(full)>1:return full,'multiple'
    side=max(1,round(.8*min(width,height)))
    left,top=(width-side)//2,(height-side)//2
    local=_scan(engine,frame[top:top+side,left:left+side])
    mapped=[[left+x,top+y,w,h,q] for x,y,w,h,q in local]
    if len(local)>1:return mapped,'multiple'
    if not local:return [],'center'
    x,y,w,h,q=local[0]
    if not (0<x<x+w<side and 0<y<y+h<side):return [],'center'
    if full and full[0][4]>=.5:
        ax,ay,aw,ah,aq=full[0]
        if abs(left+x+w/2-ax-aw/2)>.6*max(w,aw) or abs(top+y+h/2-ay-ah/2)>.6*max(h,ah):
            return full+mapped,'multiple'
    return mapped,'center'
