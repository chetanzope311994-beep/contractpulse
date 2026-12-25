import asyncio
import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Annotated

import jwt
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import Session, User, now

COOKIE = "pulse_session"
SCRYPT = {"n": 2**14, "r": 8, "p": 5, "maxmem": 64 * 1024 * 1024}

router = APIRouter(prefix="/api/auth", tags=["auth"])


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, **SCRYPT).hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **SCRYPT)
    return hmac.compare_digest(candidate.hex(), digest)


# Checked when an email is unknown, so timing does not reveal who has an account.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


class LoginLimiter:
    """At most ``limit`` failed logins per address and email in ``window`` seconds."""

    def __init__(self, limit: int = 8, window: float = 300) -> None:
        self.limit, self.window = limit, window
        self.failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.window
        for key in list(self.failures):
            times = self.failures[key]
            while times and times[0] < cutoff:
                times.popleft()
            if not times:
                del self.failures[key]

    def blocked(self, key: tuple[str, str]) -> bool:
        self._prune()
        return len(self.failures.get(key, ())) >= self.limit

    def failed(self, key: tuple[str, str]) -> None:
        self.failures[key].append(time.monotonic())

    def clear(self, key: tuple[str, str]) -> None:
        self.failures.pop(key, None)


limiter = LoginLimiter()


class Credentials(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def _lowercase(cls, value: str) -> str:
        return value.lower()


class UserOut(BaseModel):
    id: int
    email: str


def _start_session(response: Response, user: User) -> UserOut:
    expires = now() + timedelta(hours=settings.session_hours)
    token = jwt.encode({"sub": str(user.id), "exp": expires}, settings.secret_key, algorithm="HS256")
    # HttpOnly hides the token from scripts; SameSite=Strict blocks cross-site requests.
    response.set_cookie(
        COOKIE,
        token,
        max_age=settings.session_hours * 3600,
        httponly=True,
        samesite="strict",
        secure=settings.cookie_secure,
    )
    return UserOut(id=user.id, email=user.email)


async def current_user(pulse_session: Annotated[str | None, Cookie()] = None) -> User:
    try:
        claims = jwt.decode(pulse_session or "", settings.secret_key, algorithms=["HS256"])
        user_id = int(claims["sub"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        raise HTTPException(401, "Please log in") from None
    # Closed before the route runs, so long-lived event streams hold no transaction.
    async with Session() as session:
        user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(401, "Please log in")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


@router.post("/register", status_code=201)
async def register(body: Credentials, response: Response) -> UserOut:
    user = User(email=body.email, password_hash=await asyncio.to_thread(hash_password, body.password))
    async with Session() as session:
        session.add(user)
        try:
            await session.commit()
        except IntegrityError:
            raise HTTPException(409, "An account with this email already exists") from None
    return _start_session(response, user)


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response) -> UserOut:
    key = (request.client.host if request.client else "", body.email)
    if limiter.blocked(key):
        raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
    async with Session() as session:
        user = await session.scalar(select(User).where(User.email == body.email))
    stored = user.password_hash if user else _DUMMY_HASH
    valid = await asyncio.to_thread(verify_password, body.password, stored)
    if not user or not valid:
        limiter.failed(key)
        raise HTTPException(401, "Wrong email or password")
    limiter.clear(key)
    return _start_session(response, user)


@router.post("/logout", status_code=204)
async def logout(response: Response) -> None:
    response.delete_cookie(COOKIE, httponly=True, samesite="strict", secure=settings.cookie_secure)


@router.get("/me")
async def me(user: CurrentUser) -> UserOut:
    return UserOut(id=user.id, email=user.email)
