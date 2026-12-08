"""Що видно в JWT без жодного ключа: логін на локальному сервері і розкодування payload.

Токен нікуди не надсилається і не друкується (це ключ доступу): лише розкодований вміст.
Облікові дані беруться зі змінних оточення MANUAL_EMAIL / MANUAL_PASSWORD.
"""

import json
import os
import urllib.parse
import urllib.request
from datetime import UTC, datetime

import jwt

BASE_URL = "http://127.0.0.1:8000"


def login(email: str, password: str) -> str:
    data = urllib.parse.urlencode({"username": email, "password": password}).encode()
    with urllib.request.urlopen(f"{BASE_URL}/auth/token", data=data, timeout=5) as response:
        return json.load(response)["access_token"]


def when(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


token = login(os.environ["MANUAL_EMAIL"], os.environ["MANUAL_PASSWORD"])

# verify_signature=False: ключ не потрібен, тож це може зробити будь-хто, хто має токен
header = jwt.get_unverified_header(token)
payload = jwt.decode(token, options={"verify_signature": False})  # pyright: ignore[reportUnknownMemberType]

print("header :", json.dumps(header))
print("payload:", json.dumps(payload))
print()
print("sub        :", repr(payload["sub"]), "(рядок, id користувача)")
print("iat (видано):", when(payload["iat"]))
print("exp (діє до):", when(payload["exp"]))
print("TTL        :", (payload["exp"] - payload["iat"]) // 60, "хв")
print("claims     :", sorted(payload))
print()
print("довжина токена:", len(token), "символів; частин:", len(token.split(".")))
