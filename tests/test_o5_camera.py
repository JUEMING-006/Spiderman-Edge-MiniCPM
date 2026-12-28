import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from tools.o5_camera import VisionState, may_start, official_owner


class CameraTests(unittest.TestCase):
    def test_desktop_parent_must_own_real_child(self):
        with TemporaryDirectory() as tmp:
            proc = Path(tmp)
            owner, child = proc/'12', proc/'23'
            owner.mkdir()
            child.mkdir()
            (owner/'exe').touch()
            (owner/'comm').write_text('python3')
            (owner/'cmdline').write_bytes(b'/maixapp/apps/map_omni_cam2/main.py')
            binary = child/'exe'
            binary.touch()
            with patch.object(Path,'resolve',return_value=Path('/maixapp/apps/map_omni_cam2')):
                (child/'stat').write_text('23 (worker) R 1')
                self.assertFalse(official_owner(12,binary,proc))
                (child/'stat').write_text('23 (worker) R 12')
                self.assertTrue(official_owner(12,binary,proc))

    def test_lease(self):
        args = dict(official=True, audio=True, private=False, memory=240, cmm=360, busy=True)
        self.assertTrue(may_start(**args))
        for key,value in dict(official=False,audio=False,private=True,memory=120,cmm=30,busy=False).items():
            self.assertFalse(may_start(**{**args,key:value}))

    def test_no_old_status(self):
        s = VisionState()
        self.assertNotIn('已设防',s.describe(0))
        s.frame(100, 102, True, False, 12, 54)
        self.assertIn('已设防',s.describe(103))
        self.assertNotIn('已设防',s.describe(2400))
        self.assertNotIn('已设防',s.describe(90))
        s.stop()
        self.assertNotIn('已设防',s.describe(103))

    def test_gaps_and_cover(self):
        s = VisionState()
        s.frame(10,20,False,False,8,40)
        self.assertIn('校准',s.describe(80))
        s.frame(400,420,True,True,8,40)
        self.assertIn('遮挡',s.describe(460))
        self.assertEqual(s.stats()['frames'],2)
        with self.assertRaises(ValueError):
            s.frame(400,421,True,False,9,51)
        with self.assertRaises(ValueError):
            s.frame(500,2800,True,False,9,51)
