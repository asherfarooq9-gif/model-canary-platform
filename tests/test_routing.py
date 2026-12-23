from canary.routing import is_canary_user


def share(percent: int, salt: str = "r1") -> set[str]:
    return {f"u{i}" for i in range(20_000) if is_canary_user(f"u{i}", salt, percent)}


def test_share_of_users_matches_the_weight() -> None:
    assert abs(len(share(10)) / 20_000 - 0.10) < 0.01
    assert share(0) == set()


def test_users_on_the_canary_stay_on_it_when_the_weight_grows() -> None:
    assert share(10) < share(50)


def test_each_rollout_picks_different_users() -> None:
    overlap = len(share(10, "r1") & share(10, "r2")) / len(share(10, "r1"))
    assert overlap < 0.2
