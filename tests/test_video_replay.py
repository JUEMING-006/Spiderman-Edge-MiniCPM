"""Local files and synthetic frames only, with no device or network."""
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spiderman.app.video_replay import ReplaySession, frames
from spiderman.app.watch import History, Watch, WatchError


@unittest.skipUnless(find_spec("cv2") and find_spec("PIL"), "optional watch dependencies")
class ReplayTests(unittest.TestCase):
    def test_local_video_decode_and_tagged_frames(self):
        import cv2
        import numpy as np
        with TemporaryDirectory() as folder:
            path = Path(folder) / "演练.avi"
            writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 12, (320, 240))
            self.assertTrue(writer.isOpened())
            try:
                for i in range(8):
                    writer.write(np.full((240, 320, 3), i*20, dtype=np.uint8))
            finally:
                writer.release()
            decoded = list(frames(path))
            self.assertEqual(len(decoded), 4)
            self.assertAlmostEqual(decoded[3][0], .5)
            self.assertEqual(decoded[0][1].size, (640, 480))
            session = ReplaySession(path)
            session.thread.start()
            try:
                _, first = session.frames.get(timeout=4)
                _, later = session.frames.get(timeout=4)
                self.assertEqual(first.frame.source_id, session.source)
                self.assertTrue(session.source.startswith("replay-"))
                self.assertNotEqual(ReplaySession(path).source, session.source)
                self.assertGreater(later.frame.observed_at_ms, first.frame.observed_at_ms)
                self.assertNotEqual(first.frame.evidence_id, later.frame.evidence_id)
                self.assertGreater(later.mean, first.mean)
                live = History(":memory:")
                self.addCleanup(live.db.close)
                with self.assertRaises(WatchError):
                    live.add(Watch(session.source), first, (), ("down",))
            finally:
                session.stop.set()
                self.assertTrue(session.done.wait(3))

    def test_no_url_or_missing_video(self):
        with patch("cv2.VideoCapture") as capture:
            for path in ("https://example.invalid/video.mp4", "absent.mkv"):
                with self.assertRaises(ValueError):
                    next(frames(path))
            capture.assert_not_called()

    def test_builtin_sequence_triggers_all_light_and_cover_events(self):
        from spiderman.mocks.watch_clip import room
        from spiderman.app import video_replay
        session = ReplaySession(None)
        watch = Watch(session.source)
        seen = []
        times = list(range(0, 34000, 500))
        with patch.object(video_replay, "frames", return_value=((0, room(i/1000)) for i in times)), \
                patch.object(video_replay, "now_ms", side_effect=times):
            session.thread.start()
            try:
                for _ in times:
                    _, item = session.frames.get(timeout=3)
                    seen.extend(watch.feed(item, (), item.frame.observed_at_ms))
            finally:
                session.stop.set()
                self.assertTrue(session.done.wait(3))
        self.assertEqual(seen, ["up", "cover", "down"])
