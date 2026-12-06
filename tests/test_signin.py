"""Automatic sign-in for the command token."""

import re

import aiohttp
import pytest
from aioresponses import aioresponses

from kohler_anthem import KohlerConfig
from kohler_anthem.auth import B2CSignInAuth
from kohler_anthem.exceptions import (
    AuthenticationError,
    InvalidCredentialsError,
    SignInError,
)

AUTHORIZE = re.compile(r".*/oauth2/v2\.0/authorize.*")
CREDENTIALS = re.compile(r".*/SelfAsserted.*")
CONFIRMED = re.compile(r".*/confirmed.*")
TOKEN = re.compile(r".*/oauth2/v2\.0/token")
PAGE = (
    'var SETTINGS = {"csrf":"c","transId":"t","api":"A",'
    '"hosts":{"tenant":"/tenant","policy":"P"}};'
)
TOKENS = {"access_token": "access", "refresh_token": "new", "expires_in": "3600"}


def auth(refresh_token=None):
    return B2CSignInAuth(
        KohlerConfig(
            username="u",
            password="p",
            client_id="id",
            apim_subscription_key="k",
            b2c_refresh_token=refresh_token,
        )
    )


def mock_sign_in(m, status="200", location="msauth://app/x?code=abc"):
    m.get(AUTHORIZE, body=PAGE)
    m.post(CREDENTIALS, body=f'{{"status":"{status}"}}', content_type="text/json")
    m.get(CONFIRMED, status=302, headers={"Location": location} if location else {})


async def run(subject):
    async with aiohttp.ClientSession() as session:
        await subject.refresh(session)


async def test_signs_in_without_a_saved_token():
    subject = auth()
    with aioresponses() as m:
        mock_sign_in(m)
        m.post(TOKEN, payload=TOKENS)
        await run(subject)
    assert subject.current_refresh_token == "new"


async def test_signs_in_again_when_token_is_rejected():
    subject = auth("old")
    with aioresponses() as m:
        m.post(TOKEN, status=400, payload={"error": "invalid_grant"})
        mock_sign_in(m)
        m.post(TOKEN, payload=TOKENS)
        await run(subject)
    assert subject.current_refresh_token == "new"


async def test_server_error_does_not_sign_in():
    subject = auth("old")
    with aioresponses() as m:
        m.post(TOKEN, status=503, payload={"error": "unavailable"})
        with pytest.raises(AuthenticationError):
            await run(subject)
        assert len(m.requests) == 1
    assert subject.current_refresh_token == "old"


async def test_bad_password_is_not_retried():
    subject = auth()
    with aioresponses() as m:
        mock_sign_in(m, status="400")
        for _ in range(2):
            with pytest.raises(InvalidCredentialsError):
                await run(subject)
        assert sum(len(calls) for calls in m.requests.values()) == 2


async def test_unexpected_extra_page_is_reported():
    with aioresponses() as m:
        mock_sign_in(m, location=None)
        with pytest.raises(SignInError):
            await run(auth())
