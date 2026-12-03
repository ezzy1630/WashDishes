import pytest
from test_sequences import jpeg

from wash_dishes import proof_move
from wash_dishes.proof_move import MoveOrigin, previous_surface

DESTINATION = [.60, .51, .08, .08]
ORIGIN = [.28, .51, .08, .08]
AREAS = [{"id": "stove", "role": "dirty", "box": [.22, .46, .18, .18]},
         {"id": "counter", "role": "dirty", "box": [.59, .46, .18, .22]}]


@pytest.mark.parametrize("failure", [None, "joined mask", "gap", "jump", "source not stable",
                                     "destination occupied", "storage"])
def test_trace_follows_one_item_back_to_its_previous_surface(failure):
    observations = [(10, DESTINATION), (9.5, [.55, .51, .08, .08]), (9, [.47, .51, .08, .08]),
                    (8.5, [.39, .51, .08, .08]), (8, [.32, .51, .08, .08]),
                    (7.5, ORIGIN), (7, ORIGIN), (6.5, ORIGIN), (6, ORIGIN)]
    if failure == "gap":
        del observations[1:4]
    elif failure == "jump":
        observations[1] = (9.5, ORIGIN)
    elif failure == "joined mask":
        observations[1:1] = [(9.8, [.53, .42, .20, .22]), (9.6, DESTINATION)]
    elif failure == "source not stable":
        observations = observations[:-2]
    areas = [AREAS[0] | {"role": "storage"}, AREAS[1]] if failure == "storage" else AREAS
    pictures = ((at, box, str(at).encode(), "") for at, box in observations)
    origin = previous_surface(pictures, DESTINATION, areas, (7.5, 11),
                              lambda _: failure != "destination occupied")
    if failure in (None, "joined mask"):
        assert origin.area == "stove" and origin.box == ORIGIN
        assert origin.at == 6 and origin.pickup_at == 7.5 and origin.jpeg == b"6"
    else:
        assert origin is None


def test_earlier_set_down_is_bracketed_by_real_stationary_views(monkeypatch):
    dish = jpeg((40, 110, 200))
    empty = jpeg((220, 90, 50))

    class Journal:
        def frames(self, *_):
            return []

    def photos(_segments, times, *, deadline):
        return {at: (at, dish if at >= 232.5 else empty) for at in times}

    monkeypatch.setattr(proof_move, "recorded_photos", photos)
    origin = MoveOrigin("counter", ORIGIN, 270, 272, dish, 275)
    found, before, left = proof_move.prior_arrival([(180, 300, None)], Journal(), origin)
    assert found["left_at"] == 232.5
    assert found["box"] == ORIGIN
    assert before == empty and left == dish
