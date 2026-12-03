from wash_dishes.proof_activity import return_candidates, select_activity


def test_return_checks_earlier_matching_views_but_does_not_bridge_missing_recordings():
    data = [(0, .9), (2, .85), (4, .25), (6, .32), (8, .86), (10, .24), (12, .23), (14, .22)]
    assert return_candidates(data) == [4, 10]
    assert return_candidates([(0, .9), (2, .85), (12, .2), (14, .2), (16, .2)]) == []
    across_gap = [(0, .2), (1, .2), (8, .8), (9, .7), (10, .2), (11, .2), (12, .2)]
    assert return_candidates(iter(across_gap)) == [10]
    assert return_candidates(across_gap) == [10]


def test_earlier_handling_requires_three_separate_views_and_one_actor():
    frames = [dict(at=n, actor_run=1, use_score=.95) for n in (1, 1.5, 4.5, 8)]
    assert select_activity(frames) == [frames[0], frames[-1]]
    assert select_activity(frames[:-1]) == []
    assert select_activity([*frames, dict(at=12, actor_run=2, use_score=.94)]) == []
