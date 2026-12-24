"""MaixCAM2 NPU detection on the same raw image that supplies each JPEG."""
WORLD_LABELS = ("fire on screen or fire in room", "smoke", "person", "lamp")


class Detectors:
    def __init__(self, home, nn, image):
        self.people = self.world = None
        self.errors = []
        # Fixed numeric diagnostics only; never raw image or free-form text.
        self.last = {"person_max": 0.0, "person_box_max": 0.0,
                     "fire_max": 0.0, "smoke_max": 0.0}
        try:
            self.people = nn.YOLO11("/root/models/yolo11n.mud", False)
            if self.people.labels[0] != "person":
                raise ValueError("unexpected model")
        except Exception:
            self.people = None
            self.errors.append("人员")
        try:
            labels, features = home / "world-v1.txt", home / "world-v1.bin"
            if tuple(labels.read_text("ascii").splitlines()) != WORLD_LABELS:
                raise ValueError("unexpected labels")
            if features.stat().st_size != 8192:
                raise ValueError("unexpected features")
            self.world = nn.YOLOWorld("/root/models/yolo-world_4_class.mud",
                                      str(features), str(labels), False)
            if list(self.world.labels) != labels.read_text("ascii").splitlines():
                raise ValueError("unexpected model")
        except Exception:
            self.world = None
            self.errors.append("烟火")
        # Some firmware builds emit spurious detections on the first inference.
        blank = image.from_bytes(640, 480, image.Format.FMT_RGB888, bytes(640*480*3), copy=True)
        self.detect(blank)

    def detect(self, raw):
        boxes, hazards, allowed = [], set(), False
        self.person_candidate = False
        diag = {"person_max": 0.0, "person_box_max": 0.0,
                "fire_max": 0.0, "smoke_max": 0.0}
        if self.people is not None:
            try:
                objects = self.people.detect(raw, conf_th=.25, iou_th=.45)
                persons = [o for o in objects if o.class_id == 0]
                self.person_candidate = bool(persons)
                diag["person_max"] = max((float(o.score) for o in persons), default=0.0)
                diag["person_box_max"] = max(
                    (float(o.score) for o in persons if o.score >= .45), default=0.0)
                boxes = [(o.x, o.y, o.w, o.h) for o in persons if o.score >= .45]
                allowed = not persons
            except Exception:
                self.people = None
                self.errors.append("人员")
        if self.world is not None:
            try:
                for obj in self.world.detect(raw, conf_th=.45, iou_th=.45):
                    if obj.class_id == 2:
                        self.person_candidate = True
                        allowed = False
                        diag["person_max"] = max(diag["person_max"], float(obj.score))
                        diag["person_box_max"] = max(diag["person_box_max"], float(obj.score))
                    elif obj.class_id == 0 and obj.score >= .45:
                        hazards.add("fire")
                    elif obj.class_id == 1 and obj.score >= .55:
                        hazards.add("smoke")
                    if obj.class_id == 0:
                        diag["fire_max"] = max(diag["fire_max"], float(obj.score))
                    elif obj.class_id == 1:
                        diag["smoke_max"] = max(diag["smoke_max"], float(obj.score))
            except Exception:
                self.world = None
                self.errors.append("烟火")
                allowed = False
        self.last = diag
        return boxes, hazards, allowed
