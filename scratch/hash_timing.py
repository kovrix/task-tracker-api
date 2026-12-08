"""Порівняння швидкості Argon2 (pwdlib) і sha256: чому sha256 не годиться для паролів."""

import hashlib
import os
import statistics
import time

from task_tracker_api.security import password_hash

PASSWORD = "correct horse battery staple"
SALT = os.urandom(16)


def bench(fn, n: int) -> float:
    """Середній час одного виклику, секунди."""
    fn()  # прогрів
    times = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return statistics.mean(times)


argon = bench(lambda: password_hash.hash(PASSWORD), 20)
sha = bench(lambda: hashlib.sha256(SALT + PASSWORD.encode()).digest(), 200_000)

print(f"argon2 hash : {argon * 1000:10.3f} ms/hash  ({1 / argon:>14,.1f} hash/s)")
print(f"sha256+salt : {sha * 1e6:10.3f} µs/hash  ({1 / sha:>14,.0f} hash/s)")
print(f"sha256 швидший у {argon / sha:,.0f} разів")
