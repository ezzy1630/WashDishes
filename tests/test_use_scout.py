from scripts.scout_use import neighbors, proposals


def test_source_context_cannot_cross_a_gap_or_repeat_a_picture():
    frames = [(1., b'before'), (2.5, b'center'), (4., b'after')]
    assert neighbors(frames, 2.5) == (frames, 1)
    assert neighbors(frames, 1.) == (frames, 0)
    assert neighbors(frames, 4.) == (frames, 2)
    assert neighbors([frames[0], (2.5, b'before'), frames[2]], 2.5) is None
    assert neighbors([frames[0], (3.4, b'other'), frames[2]], 2.5) is None


def test_candidate_can_be_away_from_eventual_deposit_but_must_have_one_visible_actor():
    dish = {'box': [.2, .4, .06, .08], 'kind': 'plate', 'score': .8}
    actor = {'box': [.18, .2, .18, .55], 'kind': 'person', 'score': .8}
    far = {'box': [.72, .2, .1, .42], 'kind': 'person', 'score': .9}
    assert list(proposals([far, dish, actor])) == [(dish, actor)]
    assert not list(proposals([far, dish]))
    assert not list(proposals([dish, actor, actor | {'box': [.23, .22, .15, .45]}]))
