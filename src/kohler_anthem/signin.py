"""Unattended sign-in against the B2C_1A_signin policy.

Drives the same hosted sign-in page a browser would: load the authorize page,
post the credentials, follow it to the ``msauth://`` redirect and exchange the
code. This depends on how Azure AD B2C's page works internally, so any
surprise raises :class:`SignInError`; ``b2c_signin.py`` remains the manual way
to obtain a refresh_token.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import TYPE_CHECKING, Any

import aiohttp

from . import b2c_signin
from .exceptions import AuthenticationError, InvalidCredentialsError, SignInError

if TYPE_CHECKING:
    from .config import KohlerConfig

_MAX_REDIRECTS = 5


async def sign_in(config: KohlerConfig) -> dict[str, Any]:
    """Sign in with the configured username/password and return the token payload.

    Uses its own session so sign-in cookies never leak into the caller's.

    Raises:
        InvalidCredentialsError: Kohler rejected the username or password.
        SignInError: the sign-in page did not behave as expected.
        AuthenticationError: network error; safe to retry later.
    """
    try:
        async with aiohttp.ClientSession(
            # B2C rejects the quotes aiohttp otherwise puts around cookie values
            cookie_jar=aiohttp.CookieJar(quote_cookie=False),
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as session:
            return await _run(session, config)
    except (aiohttp.ClientError, TimeoutError) as e:
        raise AuthenticationError(f"Network error during sign-in: {e}") from e
    except (ValueError, KeyError) as e:
        raise SignInError(f"Unexpected sign-in response: {type(e).__name__}") from e


async def _run(session: aiohttp.ClientSession, config: KohlerConfig) -> dict[str, Any]:
    authorize_url, pkce = b2c_signin._build_authorize_url()
    async with session.get(authorize_url) as response:
        page = await response.text()
    match = re.search(r"var SETTINGS\s*=\s*(\{.*?\});", page, re.S)
    if not match:
        raise SignInError("Sign-in page has no SETTINGS block")
    settings = json.loads(match.group(1))

    origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(authorize_url))
    base = origin + settings["hosts"]["tenant"]
    query = {"tx": settings["transId"], "p": settings["hosts"]["policy"]}

    async with session.post(
        f"{base}/SelfAsserted",
        params=query,
        data={
            "request_type": "RESPONSE",
            "signInName": config.username,
            "password": config.password,
        },
        headers={
            "X-CSRF-TOKEN": settings["csrf"],
            "X-Requested-With": "XMLHttpRequest",
            "Referer": authorize_url,
        },
    ) as response:
        # Served as text/json, which aiohttp's .json() rejects by default
        result = json.loads(await response.text())
    if str(result.get("status")) != "200":
        raise InvalidCredentialsError(
            f"Sign-in rejected: {result.get('message', 'unknown reason')}"
        )

    url = f"{base}/api/{settings['api']}/confirmed"
    params: dict[str, str] | None = {
        "rememberMe": "false",
        "csrf_token": settings["csrf"],
        **query,
    }
    code = await _follow_to_code(session, url, params)

    async with session.post(
        config.b2c_signin_token_url,
        data={
            "client_id": config.client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": urllib.parse.unquote(b2c_signin.REDIRECT_URI),
            "code_verifier": pkce["verifier"],
            "scope": config.auth_scope,
        },
    ) as response:
        payload: dict[str, Any] = await response.json()
        if response.status != 200 or not payload.get("refresh_token"):
            raise SignInError(
                f"Code exchange failed: {payload.get('error', 'no refresh_token')}",
                status_code=response.status,
            )
    return payload


async def _follow_to_code(
    session: aiohttp.ClientSession, url: str, params: dict[str, str] | None
) -> str:
    """Follow redirects until B2C hands back the app's msauth:// URL."""
    for _ in range(_MAX_REDIRECTS):
        async with session.get(url, params=params, allow_redirects=False) as response:
            location = response.headers.get("Location", "")
        if location.startswith("msauth://"):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
            if "code" not in query:
                raise SignInError(f"Sign-in redirect had no code: {query.get('error')}")
            return query["code"][0]
        if not location:
            # An extra page: consent, verification code, terms and so on
            raise SignInError("Sign-in needs a step that cannot be automated")
        url, params = urllib.parse.urljoin(url, location), None
    raise SignInError("Too many redirects during sign-in")
