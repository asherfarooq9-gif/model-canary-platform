import hashlib

BUCKETS = 10_000


def is_canary_user(user_id: str, rollout_id: str, percent: int) -> bool:
    """Same user, same rollout, same answer. The rollout id is the salt, so each release picks new users."""
    digest = hashlib.sha256(f"{rollout_id}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8]) % BUCKETS < percent * BUCKETS // 100
