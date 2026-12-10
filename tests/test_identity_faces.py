
import pytest

from wash_dishes.vision import LocalVision


def test_face_quality_rejects_the_hand_dark_and_outside_person_failure_shapes(tmp_path):
    np = pytest.importorskip('numpy')
    cv = pytest.importorskip('cv2')
    engine = LocalVision(tmp_path)
    engine._cv, engine._np = cv, np
    head = np.random.default_rng(1).integers(50, 220, (120, 120, 3), dtype=np.uint8)
    # x,y,w,h; eyes, nose, mouth corners; score. All geometry in the anchored head crop.
    face = np.array([20, 15, 70, 90, 38, 45, 72, 45, 55, 64, 40, 85, 70, 85, .98], dtype=float)
    assert engine._usable_sighting_face(head, face)
    hand = face.copy()
    hand[4:14] = [30, 30, 33, 32, 80, 28, 27, 32, 30, 35]
    assert not engine._usable_sighting_face(head, hand)
    assert not engine._usable_sighting_face(np.zeros_like(head), face)
    outside = face.copy()
    outside[0] = 90
    assert not engine._usable_sighting_face(head, outside)
    profile = face.copy()
    profile[8] = 78
    assert not engine._usable_sighting_face(head, profile)
    assert not engine._usable_sighting_face(head, face, scale=2)
    low_score = face.copy()
    low_score[-1] = .75
    assert not engine._usable_sighting_face(head, low_score)


def test_unanchored_visit_clip_never_supplies_a_face(tmp_path):
    assert LocalVision(tmp_path).clip_face(tmp_path / 'whole-visit.mp4') is None
