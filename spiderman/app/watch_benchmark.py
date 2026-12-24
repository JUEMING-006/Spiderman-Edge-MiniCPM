"""Compare local detector throughput and clip-level alarms. No network or storage."""
import argparse
import json
from time import perf_counter

from .video_replay import frames
from .watch import Watch
from ..agent.hazards import Hazards, LABELS
from ..agent.people import WEIGHTS, YoloX
from ..device_adapter.pineacam import Frame
from ..device_adapter.preview import Sample


def measure(stream, people, hazards, expected):
    watch = Watch("replay-benchmark")
    alarms = set()
    single = dual = 0
    count = 0
    for index, (offset, picture) in enumerate(stream):
        if not index:
            people.detect(picture)
            hazards.detect(picture)
        start = perf_counter()
        people.detect(picture)
        middle = perf_counter()
        boxes = people.detect(picture)
        found = {kind for kind, _, _ in hazards.detect(picture)}
        single += middle - start
        dual += perf_counter() - middle
        count += 1
        hist = picture.convert("L").histogram()
        n = sum(hist)
        at = round(offset * 1000)
        frame = Frame(str(index), watch.source, str(index), at, b"")
        sample = Sample(frame, picture, {}, {}, sum(i*v for i, v in enumerate(hist))/n,
                        sum(hist[230:])*100/n, sum(hist[:26])*100/n, hist, 0)
        alarms.update(set(watch.feed(sample, boxes, at, hazards=found)) & set(LABELS))
    if not watch.reference or count < 10:
        raise ValueError("need a longer clip with a clear empty baseline")
    return dict(frames=count, people_fps=round(count/single, 2), dual_fps=round(count/dual, 2),
                expected=sorted(expected), alarms=sorted(alarms),
                false_positives=sorted(alarms-expected), misses=sorted(expected-alarms))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", help="approved local clip, start with a clear empty room")
    parser.add_argument("--expect", choices=["none", "fire", "smoke", "both"])
    args = parser.parse_args()
    if bool(args.video) != bool(args.expect):
        parser.error("supply both --video and --expect, or neither for synthetic negatives")
    people, hazards = YoloX(WEIGHTS), Hazards()
    if args.video:
        expected = set(LABELS) if args.expect == "both" else {args.expect} & set(LABELS)
        print(json.dumps(dict(local_clip=measure(frames(args.video), people, hazards, expected))))
    else:
        from ..mocks.watch_clip import interference
        for kind in ("reflection", "screen", "steam"):
            print(json.dumps({kind: measure(interference(kind), people, hazards, set())}))


if __name__ == "__main__":
    main()
