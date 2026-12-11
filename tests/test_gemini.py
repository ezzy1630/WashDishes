import io
import json
from http.client import IncompleteRead
from urllib.error import URLError

import pytest
from PIL import Image
from test_proof_checks import BEFORE, BOX, LEFT

from wash_dishes import gemini


@pytest.fixture
def replies(monkeypatch):
    sent, answers = [], []

    def urlopen(request, *, timeout):
        sent.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(gemini, "urlopen", urlopen)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return sent, answers


def test_no_key_means_no_check(tmp_path, replies):
    assert gemini.checker(tmp_path) is None


def test_the_saved_key_asks_about_both_pictures_in_order(tmp_path, replies):
    sent, answers = replies
    (tmp_path / "gemini-key").write_text("secret\n")
    answers.append({"answers": {"already_there": {"type": "noul", "noul": .93, "confidence": .9}}})
    assert gemini.checker(tmp_path)(BEFORE, LEFT, BOX) == .93
    [request] = sent
    assert request.get_header("X-goog-api-key") == "secret" and "secret" not in request.full_url
    body = json.loads(request.data)
    assert body["model"] == "gemini-decision-1" and list(body["questions"]) == ["already_there"]
    import base64
    first, second = [Image.open(io.BytesIO(base64.b64decode(part["data"]))) for part in body["input"] if part["type"] == "image"]
    middle = (first.width // 2, first.height // 2)
    assert first.getpixel(middle)[2] > 150 and second.getpixel(middle)[0] > 150  # blue before, red after


@pytest.mark.parametrize("answer", [URLError("offline"), TimeoutError(), IncompleteRead(b""), {"error": {"code": "safety"}}, {"answers": {}}])
def test_no_answer_leaves_the_decision_to_the_local_checks(tmp_path, replies, answer):
    _, answers = replies
    answers.append(answer)
    assert gemini.already_there("secret", BEFORE, LEFT, BOX) is None
