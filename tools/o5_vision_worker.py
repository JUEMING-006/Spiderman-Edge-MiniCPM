"""Short-lived Maix worker. The parent passes only a verified lease and a stats pipe."""
import os
from pathlib import Path
import select
import sys
import time


def run():
    channel, owner, inode = map(int, sys.argv[1:4])
    busy_path = Path('/maixapp/modelbest/run/busy')
    parent = os.getppid()
    expires = time.monotonic() + 180

    def current():
        if (os.getppid()!=parent or parent<=1 or time.monotonic()>=expires
                or select.select([0], [], [], 0)[0]):
            return False
        try:
            return (busy_path.lstat().st_ino == inode and busy_path.read_text().strip()==str(owner)
                    and Path('/proc',str(owner)).exists())
        except OSError:
            return False

    def step(code, *numbers):
        os.write(channel, (' '.join(map(str,(code, *numbers)))+'\n').encode('ascii'))

    if not current():
        return
    import resource
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    sys.path[:0] = ['/maixapp/apps/spiderman_edge','/maixapp/apps/spiderman_edge/edge-im.zip']
    from maix import camera, nn, image
    from camera_watch import camera_only, read_sample, now_ms, EdgeWatch
    from detectors import Detectors
    step(1)
    if not current():
        return
    home = Path('/root/.spiderman-edge')
    models = Detectors(home, nn, image)
    if models.errors:
        step(7)
        return
    step(2)
    if not current():
        return
    with camera_only(camera) as cam:
        step(3)
        watch = EdgeWatch('local-vision',cam)
        while current():
            started = time.monotonic()
            observed = round(started*1000)
            sample = read_sample(cam, 'local-vision', models)
            if not current():
                break
            if not sample.people_available or not sample.hazards_available:
                step(7)
                break
            events = watch.feed(sample, sample.boxes, now_ms(), hazards=sample.hazards)
            done = round(time.monotonic()*1000)
            step(4, observed, int(watch.reference is not None), int(watch.gates['cover'].active),
                 round(sample.timings['detect_ms']), done-observed, len(events))
            del sample
            delay = max(0., (0.5 if done-observed>250 else 1/3)-(time.monotonic()-started))
            if select.select([0], [], [], delay)[0]:
                break
    step(5)


if __name__ == '__main__':
    run()
