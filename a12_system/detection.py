"""YOLO object detection, motion detection, and face recognition."""

import copy
import logging
import math
import os
import pickle
import time
from typing import Optional

import cv2
import numpy as np

from . import scorer_client
from .face_backend import (
    DEFAULT_COSINE_THRESHOLD,
    DEFAULT_DETECT_MAX_SIDE,
    DEFAULT_MIN_FACE_SIZE,
    SFACE_BACKEND,
    SFaceBackend,
    best_match,
    read_gallery,
)
from .face_result import _MIN_BOX_PIXELS, FaceOutcome, FaceResult

def crop_person_box(frame: np.ndarray, box, margin: float = 0.25) -> np.ndarray:
    """Narrow a frame to the detected person, with room for the head.

    YOLO person boxes clip the crown, and a face detector given a headless
    crop finds nothing — hence the margin. Falls back to the whole frame
    rather than to nothing, so a missing or degenerate box degrades to the old
    behaviour instead of silently skipping the check.
    """
    return crop_person_box_with_origin(frame, box, margin)[0]


def crop_person_box_with_origin(frame: np.ndarray, box, margin: float = 0.25):
    """The crop of `crop_person_box` and the frame pixel of its top-left corner.

    A face row found in the crop is in crop pixels, and the person box moves
    between checks. Comparing two rows for motion is only meaningful once both
    are moved back into the frame, which needs this origin.
    """
    if box is None:
        return frame, (0, 0)
    try:
        x1, y1, x2, y2 = (int(v) for v in box)
    except (TypeError, ValueError, OverflowError):
        return frame, (0, 0)
    width, height = x2 - x1, y2 - y1
    if width < _MIN_BOX_PIXELS or height < _MIN_BOX_PIXELS:
        return frame, (0, 0)

    pad_x, pad_y = int(width * margin), int(height * margin)
    frame_h, frame_w = frame.shape[:2]
    x1 = max(0, x1 - pad_x)
    y1 = max(0, y1 - pad_y)
    x2 = min(frame_w, x2 + pad_x)
    y2 = min(frame_h, y2 + pad_y)
    if x2 - x1 < _MIN_BOX_PIXELS or y2 - y1 < _MIN_BOX_PIXELS:
        return frame, (0, 0)
    return frame[y1:y2, x1:x2], (x1, y1)


def face_row_in_frame(face_row, origin):
    """A YuNet row moved from crop pixels to frame pixels; None stays None.

    Box corner and the five landmarks are positions; width, height and the
    detector score are not, and are left alone.
    """
    if face_row is None:
        return None
    try:
        row = np.array(face_row, dtype=np.float64).ravel()
    except (TypeError, ValueError):
        return None
    if row.size < 14:
        return None
    dx, dy = float(origin[0]), float(origin[1])
    row[[0, 4, 6, 8, 10, 12]] += dx
    row[[1, 5, 7, 9, 11, 13]] += dy
    return row


class Detector:
    def __init__(self, config: dict, script_dir: str):
        self.config = config
        self.script_dir = script_dir
        self.net = None
        self.coco_classes: list[str] = []
        self.known_face_encodings: list = []
        self.known_face_names: list[str] = []
        self.previous_frame_gray: Optional[np.ndarray] = None
        self.motion_streak = 0
        self.is_ultralytics_v8 = False
        self.last_person_box = None
        self.last_lead_face_row = None
        self.face_backend = None
        self.face_cosine_threshold = DEFAULT_COSINE_THRESHOLD
        self._remote_failure_until = 0.0

        self._init_yolo()
        self._init_face_recognition()

    def _init_yolo(self) -> None:
        if not self.config["yolo"]["enabled"]:
            return

        try:
            weights = os.path.join(self.script_dir, self.config["yolo"]["weights"])
            names = os.path.join(self.script_dir, self.config["yolo"]["names"])

            basename = os.path.basename(weights).lower()
            self.is_ultralytics_v8 = any(
                tag in basename for tag in ["yolov8", "yolov9", "yolov10", "yolov11", "yolo11"]
            )
            model_type = "YOLOv11/v8 Ultralytics" if self.is_ultralytics_v8 else "YOLOv5"
            logging.info(f"Loading {model_type} ONNX model: {os.path.basename(weights)}")

            self.net = cv2.dnn.readNetFromONNX(weights)
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)

            with open(names, "r") as f:
                self.coco_classes = [line.strip() for line in f.readlines()]

            logging.info("YOLO model loaded successfully")
        except Exception as e:
            logging.error(f"YOLO load failed: {e}")
            self.net = None

    def _init_face_backend(self) -> bool:
        """Wire OpenCV's YuNet + SFace, if the two model files are present.

        Returns False when the models are missing or the backend refuses to
        build, so recognition stays off rather than half-configured.
        """
        cfg = self.config.get("face_recognition", {})
        if cfg.get("backend", SFACE_BACKEND) != SFACE_BACKEND:
            return False

        models_dir = cfg.get(
            "known_faces_dir", os.environ.get("A12_DATA_DIR", self.script_dir)
        )
        detector_path, recognizer_path = self._face_model_paths(cfg)
        missing = [p for p in (detector_path, recognizer_path) if not os.path.exists(p)]
        if missing:
            logging.warning(f"SFace backend unavailable, missing: {', '.join(missing)}")
            return False

        self.face_cosine_threshold = float(
            cfg.get("cosine_threshold", DEFAULT_COSINE_THRESHOLD)
        )
        try:
            self.face_backend = self._new_sface_backend(cfg, detector_path, recognizer_path)
        except Exception as e:
            logging.error(f"SFace backend init failed: {e}")
            self.face_backend = None
            return False

        for pkl_path in self._gallery_paths(cfg, models_dir):
            try:
                with open(pkl_path, "rb") as handle:
                    encodings, names = read_gallery(pickle.load(handle), SFACE_BACKEND)
            except Exception as e:
                logging.error(f"Could not read face gallery {pkl_path}: {e}")
                continue
            self.known_face_encodings.extend(encodings)
            self.known_face_names.extend(names)

        logging.info(
            f"SFace backend ready, {len(self.known_face_names)} enrolled encodings"
        )
        return True

    def _face_model_paths(self, cfg: dict) -> tuple:
        models_dir = cfg.get(
            "known_faces_dir", os.environ.get("A12_DATA_DIR", self.script_dir)
        )
        return (
            os.path.join(models_dir, cfg.get("yunet_model", "face_detection_yunet_2023mar.onnx")),
            os.path.join(models_dir, cfg.get("sface_model", "face_recognition_sface_2021dec.onnx")),
        )

    def _new_sface_backend(self, cfg: dict, detector_path: str, recognizer_path: str):
        return SFaceBackend.from_paths(
            detector_path,
            recognizer_path,
            self.face_cosine_threshold,
            float(cfg.get("detector_score_threshold", 0.6)),
            min_face_size=int(cfg.get("min_face_size", DEFAULT_MIN_FACE_SIZE)),
            detect_max_side=int(cfg.get("detect_max_side", DEFAULT_DETECT_MAX_SIDE)),
        )

    def shadow_copy(self) -> "Optional[Detector]":
        """A Detector for a second thread: same gallery, its own face models.

        OpenCV's FaceDetectorYN and FaceRecognizerSF each wrap one dnn::Net
        whose input size and blobs change on every call, so one instance must
        not run in two threads at once. `identify_person` also writes
        `last_lead_face_row` and reads it back. The copy shares the gallery
        lists (never changed after start-up) and gets fresh model objects, so
        neither thread ever waits for, or corrupts, the other. None when the
        main detector has no face backend.
        """
        if getattr(self, "face_backend", None) is None:
            return None
        cfg = self.config.get("face_recognition", {}) or {}
        detector_path, recognizer_path = self._face_model_paths(cfg)
        twin = copy.copy(self)
        twin.face_backend = self._new_sface_backend(cfg, detector_path, recognizer_path)
        twin.last_lead_face_row = None
        twin.last_person_box = None
        twin.previous_frame_gray = None
        twin.net = None  # never runs YOLO
        return twin

    def _gallery_paths(self, cfg: dict, default_dir: str) -> list:
        """Galleries for THIS backend only.

        The gallery carries the backend that produced it and `read_gallery`
        refuses anything else, so a file from another embedding space can never
        be compared against these — that would produce confident nonsense.
        """
        paths = []
        for filename in cfg.get("sface_gallery_paths", ["known_faces_sface.pkl"]):
            path = filename if os.path.isabs(filename) else os.path.join(default_dir, filename)
            if os.path.exists(path):
                paths.append(path)
            else:
                logging.warning(f"{path} not found")
        return paths

    def _init_face_recognition(self) -> None:
        if not self.config.get("face_recognition", {}).get("enabled"):
            return
        if not self._init_face_backend():
            logging.warning(
                "Face recognition is enabled but no backend could be built; "
                "checks will report UNAVAILABLE"
            )

    def detect_motion(self, frame: np.ndarray) -> bool:
        """Returns True if motion is detected via frame differencing."""
        if not self.config["motion"]["enabled"]:
            return False

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)

        motion_detected = False
        if self.previous_frame_gray is not None and self.previous_frame_gray.shape != gray.shape:
            # The camera changed resolution: absdiff would raise on every
            # later frame because the stored one is only replaced after it.
            self.previous_frame_gray = None
            self.motion_streak = 0
        if self.previous_frame_gray is not None:
            frame_diff = cv2.absdiff(self.previous_frame_gray, gray)
            thresh = cv2.threshold(
                frame_diff, self.config["motion"]["threshold"], 255, cv2.THRESH_BINARY
            )[1]
            # Remove isolated IR/compression speckles before joining real moving areas.
            thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, None, iterations=1)
            thresh = cv2.dilate(thresh, None, iterations=2)
            contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

            min_area = self.config["motion"]["min_contour_area"]
            significant = [c for c in contours if cv2.contourArea(c) > min_area]

            if significant:
                self.motion_streak += 1
                required = max(1, int(self.config["motion"].get("min_consecutive_frames", 1)))
                motion_detected = self.motion_streak >= required
                if self.config.get("debug_detection", False):
                    max_area = max(cv2.contourArea(c) for c in significant)
                    logging.debug(
                        f"Motion: {len(significant)} contours, "
                        f"max_area={int(max_area)}, threshold={self.config['motion']['threshold']}"
                    )
            else:
                self.motion_streak = 0

        self.previous_frame_gray = gray
        return motion_detected

    def detect_objects(self, frame: np.ndarray) -> list[tuple[str, float]]:
        """Run YOLO inference and return list of (label, confidence)."""
        try:
            return self._detect_objects_impl(frame)
        except Exception as e:
            self.last_backend = "local"
            logging.error(f"YOLO inference failed: {e}")
            return []

    def _detect_objects_impl(self, frame: np.ndarray) -> list[tuple[str, float]]:
        """Run YOLO inference and return list of (label, confidence)."""
        self.last_person_box = None
        yolo_cfg = self.config["yolo"]
        if yolo_cfg.get("backend", "local") == "http" and yolo_cfg.get("scorer_url"):
            now = time.monotonic()
            failure_until = getattr(self, "_remote_failure_until", 0.0)
            if now < failure_until:
                logging.debug("Remote YOLO scorer circuit open for %.1fs", failure_until - now)
                scorer_client.record_fallback()
                self.last_backend = "fallback"
                return self._detect_objects_local(frame)
            detections = self._detect_objects_http(frame)
            if detections is not None:
                self._remote_failure_until = 0.0
                self.last_backend = "http"
                return detections
            backoff = max(0.0, float(yolo_cfg.get("remote_failure_backoff_seconds", 30.0)))
            self._remote_failure_until = now + backoff
            scorer_client.record_fallback()
            logging.warning(
                "Remote YOLO scorer unavailable; circuit open for %.1fs, falling back locally", backoff
            )
            self.last_backend = "fallback"
            return self._detect_objects_local(frame)
        self.last_backend = "local"
        return self._detect_objects_local(frame)

    def _detect_objects_http(self, frame: np.ndarray) -> list[tuple[str, float]] | None:
        """Use the shared scorer service; None means caller should fall back locally."""
        ok, encoded = cv2.imencode(".jpg", frame)
        if not ok:
            logging.warning("Failed to encode frame for remote YOLO scorer")
            return None
        result = scorer_client.score_image(
            self.config["yolo"]["scorer_url"],
            encoded.tobytes(),
            timeout=max(0.1, float(self.config["yolo"].get("remote_timeout_seconds", 2.0))),
        )
        if result is None:
            return None
        classes = result.get("classes") if isinstance(result, dict) else None
        if not isinstance(classes, dict):
            return []
        box = result.get("box")
        if (
            isinstance(box, (list, tuple))
            and len(box) == 4
            and all(isinstance(value, (int, float)) for value in box)
            and box[0] < box[2]
            and box[1] < box[3]
        ):
            self.last_person_box = tuple(float(value) for value in box)
        threshold = self.config["yolo"]["confidence_threshold"]
        person_threshold = min(
            threshold,
            float(self.config["yolo"].get("pir_notify_confidence_threshold", threshold)),
        )
        allowed_classes = self.config["yolo"].get("classes", ["person", "bird"])
        detections = []
        for label in allowed_classes:
            try:
                confidence = float(classes.get(label, 0.0))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(confidence):
                continue
            label_threshold = person_threshold if label == "person" else threshold
            if label_threshold <= confidence <= 1.0:
                detections.append((label, confidence))
        return detections

    def _detect_objects_local(self, frame: np.ndarray) -> list[tuple[str, float]]:
        """Run local cv2.dnn YOLO inference and return list of (label, confidence)."""
        if not self.net:
            return []

        start_time = time.time()
        height, width = frame.shape[:2]
        class_ids, confidences, boxes = [], [], []
        threshold = self.config["yolo"]["confidence_threshold"]
        person_threshold = min(
            threshold,
            float(self.config["yolo"].get("pir_notify_confidence_threshold", threshold)),
        )
        allowed_classes = self.config["yolo"].get("classes", ["person", "bird"])

        # ONNX input: 640x640, RGB, 1/255 scaling
        blob = cv2.dnn.blobFromImage(frame, 1 / 255.0, (640, 640), (0, 0, 0), swapRB=True, crop=False)
        self.net.setInput(blob)
        outs = self.net.forward()

        if self.is_ultralytics_v8:
            # YOLOv11/v8 output: (1, 84, 8400) -> transpose to (8400, 84)
            predictions = outs[0]
            if predictions.ndim == 3:
                predictions = predictions[0]
            if predictions.shape[0] < predictions.shape[1]:
                predictions = predictions.T

            for detection in predictions:
                scores = detection[4:]
                class_id = np.argmax(scores)
                confidence = float(scores[class_id])

                if class_id < len(self.coco_classes):
                    detected_class = self.coco_classes[class_id]
                    label_threshold = person_threshold if detected_class == "person" else threshold
                    if confidence > label_threshold and detected_class in allowed_classes:
                        x_center = detection[0] * width / 640
                        y_center = detection[1] * height / 640
                        w = detection[2] * width / 640
                        h = detection[3] * height / 640
                        x = int(x_center - w / 2)
                        y = int(y_center - h / 2)
                        boxes.append([x, y, int(w), int(h)])
                        confidences.append(confidence)
                        class_ids.append(class_id)
        else:
            # YOLOv5 ONNX output: (1, 25200, 85)
            predictions = outs[0]
            conf_mask = predictions[:, 4] > min(threshold, person_threshold)
            detections = predictions[conf_mask]

            for detection in detections:
                scores = detection[5:]
                class_id = np.argmax(scores)
                confidence = scores[class_id] * detection[4]

                if class_id < len(self.coco_classes):
                    detected_class = self.coco_classes[class_id]
                    label_threshold = person_threshold if detected_class == "person" else threshold
                    if confidence > label_threshold and detected_class in allowed_classes:
                        x_center = detection[0] * width / 640
                        y_center = detection[1] * height / 640
                        w = detection[2] * width / 640
                        h = detection[3] * height / 640
                        x = int(x_center - w / 2)
                        y = int(y_center - h / 2)
                        boxes.append([x, y, int(w), int(h)])
                        confidences.append(float(confidence))
                        class_ids.append(class_id)

        # NMS
        indexes = cv2.dnn.NMSBoxes(boxes, confidences, min(threshold, person_threshold), 0.4)

        inference_time = (time.time() - start_time) * 1000
        logging.debug(f"YOLO Inference: {inference_time:.0f}ms")

        if len(indexes) == 0:
            return []

        if isinstance(indexes, tuple):
            indexes = indexes[0]

        selected = indexes.flatten()
        person_indexes = [
            i for i in selected if self.coco_classes[class_ids[i]] == "person"
        ]
        if person_indexes:
            best = max(person_indexes, key=lambda i: confidences[i])
            x, y, box_width, box_height = boxes[best]
            self.last_person_box = (x, y, x + box_width, y + box_height)
        return [(self.coco_classes[class_ids[i]], confidences[i]) for i in selected]

    def _identify_with_backend(self, backend, frame: np.ndarray) -> FaceResult:
        """Match every face in the frame against the enrolled gallery."""
        if not self.known_face_encodings:
            self.last_lead_face_row = None
            return FaceResult(FaceOutcome.UNAVAILABLE)

        # (face row, embedding) pairs when the backend can give boxes; the row
        # is what lets us tell which face is nearest the camera.
        detect = getattr(backend, "detect_and_embed", None)
        if detect is not None:
            pairs = detect(frame)
        else:
            pairs = [(None, e) for e in backend.embed(frame)]

        cfg = getattr(self, "config", {}).get("face_recognition", {}) or {}
        min_face_size = int(
            cfg.get("min_face_size", getattr(backend, "min_face_size", DEFAULT_MIN_FACE_SIZE))
        )
        if min_face_size > 0 and pairs:
            valid_pairs = []
            for face_row, embedding in pairs:
                if face_row is not None:
                    try:
                        if float(face_row[2]) < min_face_size or float(face_row[3]) < min_face_size:
                            continue
                    except (IndexError, TypeError, ValueError):
                        pass
                valid_pairs.append((face_row, embedding))
            pairs = valid_pairs

        if not pairs:
            self.last_lead_face_row = None
            return FaceResult(FaceOutcome.NO_FACE)

        # Several faces can share a frame; the best match over all of them
        # decides, so a resident standing behind a stranger is still found.
        # Two scores, on purpose. The matched one decides the identity; the
        # closest one overall is reported when nothing matched, because a
        # stranger just under the threshold is the case worth looking at.
        best_name, best_name_score = None, -1.0
        closest_score = -1.0
        matches = []
        for _, embedding in pairs:
            name, score = best_match(
                embedding,
                self.known_face_encodings,
                self.known_face_names,
                self.face_cosine_threshold,
            )
            matches.append((name, score))
            closest_score = max(closest_score, score)
            if name is not None and score > best_name_score:
                best_name, best_name_score = name, score

        # The door asks a different question: is the LARGEST face, the person
        # nearest the camera, a resident. Without boxes and more than one face
        # it cannot be answered, and an unanswerable question is a "no".
        lead = self._largest_face_index([face for face, _ in pairs])
        self.last_lead_face_row = pairs[lead][0] if lead is not None else None
        lead_name, lead_score = (None, None)
        quality = None
        if lead is not None:
            lead_name, lead_score = matches[lead]
            lead_face_box = pairs[lead][0]
            if lead_face_box is not None:
                try:
                    from .face_quality import measure_face_quality
                    quality = measure_face_quality(frame, lead_face_box)
                except Exception:
                    quality = None

        if best_name is not None:
            return FaceResult(
                FaceOutcome.RESIDENT, best_name, best_name_score,
                faces=len(pairs), lead_name=lead_name, lead_score=lead_score,
                quality=quality,
                face_row=self.last_lead_face_row,
            )
        score = closest_score if closest_score > -1.0 else None
        return FaceResult(
            FaceOutcome.STRANGER, None, score, faces=len(pairs), quality=quality,
            face_row=self.last_lead_face_row,
        )

    @staticmethod
    def _largest_face_index(faces: list):
        """Index of the biggest face, or None when it cannot be told."""
        if len(faces) == 1:
            return 0
        try:
            areas = [float(f[2]) * float(f[3]) for f in faces]
        except (TypeError, IndexError, ValueError):
            return None
        return max(range(len(areas)), key=areas.__getitem__)

    def identify_person(self, frame: np.ndarray) -> FaceResult:
        """Check one frame against the enrolled gallery.

        Returns a FaceResult so the caller can tell "nobody was recognisable"
        apart from "somebody was recognisable and is not a resident". Only the
        latter says anything about who is at the door.
        """
        backend = getattr(self, "face_backend", None)
        if backend is None:
            self.last_lead_face_row = None
            return FaceResult(FaceOutcome.UNAVAILABLE)

        try:
            return self._identify_with_backend(backend, frame)
        except Exception as e:
            # Runs inside the detection loop: a backend fault must read as
            # "nothing was established", never take the pipeline down with it.
            self.last_lead_face_row = None
            logging.error(f"Face recognition error: {e}")
            return FaceResult(FaceOutcome.ERROR)
