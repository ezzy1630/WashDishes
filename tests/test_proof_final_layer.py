from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from wash_dishes.proof_review import Judge


class Token:
    def __init__(self, hidden):
        self.hidden = hidden

    def __getitem__(self, key):
        assert key == (0, -1)
        return self

    def float(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.hidden


def test_final_layer_uses_identical_head_without_language_generation(tmp_path):
    head = {'layer': 24, 'coef': [1.0], 'intercept': 0.0, 'mean': [0.0], 'scale': [1.0]}
    judge = Judge(tmp_path, head)
    hidden = [2.0]

    def encode(*, pixels, output_hidden_states, use_cache):
        assert pixels == 'image' and not output_hidden_states and not use_cache
        return SimpleNamespace(last_hidden_state=Token(hidden))

    judge.model = SimpleNamespace(config=SimpleNamespace(model_type='qwen3_5',
                                  text_config=SimpleNamespace(num_hidden_layers=24)), model=encode)
    judge.torch = SimpleNamespace(inference_mode=nullcontext)
    judge._inputs = lambda images, prompt: {'pixels': images[0]}
    assert judge.using('image') == pytest.approx(.880797)
    hidden[0] = float('nan')
    with pytest.raises(ValueError, match='nonfinite'):
        judge.using('image')


def test_other_layer_uses_requested_hidden_state(tmp_path):
    judge = Judge(tmp_path, {'layer': 12, 'coef': [1.0], 'intercept': 0.0, 'mean': [0.0], 'scale': [1.0]})
    judge.model = SimpleNamespace(config=SimpleNamespace(model_type='qwen3_5',
                                  text_config=SimpleNamespace(num_hidden_layers=24)))

    def ask(images, prompt, *, layers):
        assert images == ['image'] and layers == [12]
        return .1, [[2.0]]

    judge.ask = ask
    assert judge.using('image') == pytest.approx(.880797)
