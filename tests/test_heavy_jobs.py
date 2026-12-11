"""Training and replays have made Ezzy's Mac unusable (Oct 9, Oct 13). Every way to load a model has to refuse there."""
import sys
from pathlib import Path

import pytest

from wash_dishes import model_setup, proof_motion
from wash_dishes.proof_review import Judge
from wash_dishes.proof_transfer import MaskTracker
from wash_dishes.story_pose import PoseRanker
from wash_dishes.verifier import Embedder
from wash_dishes.vision import LocalVision, VisionError


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("WASHDISHES_MAC_JOBS", raising=False)


def detector(root):
    vision = LocalVision(root)
    vision.status = lambda: {"ready": True}
    vision._load_detector()


def pose(root):
    weights = root / "pose.pt"
    weights.touch()
    PoseRanker(weights, root)(b"", [0, 0, 1, 1], [])


@pytest.mark.parametrize("load", [
    pytest.param(detector, id="detector"),
    pytest.param(pose, id="pose"),
    pytest.param(lambda root: Embedder(root)._load(), id="embedder"),
    pytest.param(lambda root: Judge(root, {})._load(), id="proof-judge"),
    pytest.param(lambda root: MaskTracker(root, None), id="mask-tracker"),
    pytest.param(lambda root: proof_motion.trace(root, 1, {}, root, root, "cpu"), id="motion-trace"),
    pytest.param(lambda root: model_setup.train_detector(root, Path("data.yaml")), id="training"),
])
def test_no_model_loads_on_a_mac(mac, tmp_path, load):
    with pytest.raises(VisionError, match="Run this on the Jetson"):
        load(tmp_path)
