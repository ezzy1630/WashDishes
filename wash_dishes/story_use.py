from __future__ import annotations

import re
import subprocess
import time

from .video_frames import passthrough_option, source_frame_filter


def motion_samples(segments, start, end, box, *, deadline):
    import numpy as np
    x,y,w,h = box
    samples = []
    candidates = [(a,b,path) for a,b,path in segments if b >= start and a <= end]
    order = scan_order(len(candidates))
    for index in order:
        a,b,path = candidates[index]
        previous = None
        if time.monotonic()>=deadline:
            break
        lo,hi = max(0,start-a),min(b,end)-a
        command = ['nice','-n','15','ffmpeg','-nostdin','-hide_banner','-loglevel','info',
                   '-threads','1','-t',str(hi),'-i',str(path),'-an','-filter_threads','1',
                   '-vf',f'trim=start={lo}:end={hi},{source_frame_filter(2)},crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=32:32,format=gray,showinfo',
                   '-threads','1',passthrough_option(),'passthrough','-f','rawvideo','-']
        try:
            run = subprocess.run(command,capture_output=True,timeout=max(.01,min(10,deadline-time.monotonic())))
        except subprocess.TimeoutExpired:
            break
        times = [float(t) for t in re.findall(rb'pts_time:\s*([0-9.]+)',run.stderr)]
        for index,pts in enumerate(times[:len(run.stdout)//1024]):
            patch = np.frombuffer(run.stdout,np.uint8,1024,index*1024).astype(np.float32)
            patch -= patch.mean()
            if previous is not None:
                delta = np.abs(patch-previous)
                fraction = float((delta>12).mean())
                score = float(delta.mean())*min(1,(1-fraction)/.5)
                samples.append({'at':min(b,a+pts),'motion':score,'changed_fraction':fraction})
            previous = patch
    return sorted(samples,key=lambda s:s['at'])


def scan_order(count):
    if not count:
        return []
    order = [0] if count == 1 else [0,count-1]
    gaps = [(0,count-1)]
    while gaps:
        left,right = gaps.pop(0)
        middle = (left+right)//2
        if left < middle < right:
            order.append(middle)
            gaps.extend([(left,middle),(middle,right)])
    return order


def proposal_times(samples, start, end, *, count=12):
    chosen = []
    for q in range(4):
        pool = [s for s in samples if start+q*(end-start)/4 <= s['at'] <= start+(q+1)*(end-start)/4]
        if pool:
            chosen.append(max(pool,key=lambda s:s['motion'])['at'])
    for s in sorted(samples,key=lambda s:s['motion'],reverse=True):
        if all(abs(s['at']-at)>=3 for at in chosen):
            chosen.append(s['at'])
        if len(chosen)>=count-4:
            break
    for q in (.1,.35,.65,.9):
        at = start+q*(end-start)
        if samples:
            at = min(samples,key=lambda s:abs(s['at']-at))['at']
        if all(abs(at-t)>=1 for t in chosen):
            chosen.append(at)
    return sorted(set(chosen))[:count]


def rank(frame):
    wrists = frame.get('pose',{}).get('wrists',[])
    return (bool(wrists), max((w[2] for w in wrists),default=0),
            frame.get('dish_visible',False),frame.get('spot_motion',0))
