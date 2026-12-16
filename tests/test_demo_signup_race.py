"""The per-network cap on demo signups holds when the signups arrive all
at once, and a failed signup gives its place back
(app/auth/signup.py: _sign_up_demo)."""

import asyncio
import re

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Workspace
from app.config import settings
from app.main import app
from tests.console_client import ConsoleClient

pytestmark = pytest.mark.asyncio

PER_NETWORK_CAP = 2
# Under the failed-login lockout (5), so that limit can't be what stops them.
PARALLEL_SIGNUPS = 5
_TOKEN_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


async def _demo_signups_at_once(count: int) -> list[int]:
    """Sends `count` demo signups with different usernames concurrently,
    from one browser session and one IP, and returns their status codes."""
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        page = await client.get("/console/signup")
        match = _TOKEN_FIELD.search(page.text)
        assert match, "the signup page has no CSRF token field"
        forms = [
            {
                "csrf_token": match.group(1),
                "username": f"racer-{n}",
                "password": "correct-horse-battery",
            }
            for n in range(count)
        ]
        responses = await asyncio.gather(
            *(client.post("/console/signup", data=form) for form in forms)
        )
    return [response.status_code for response in responses]


async def test_parallel_demo_signups_from_one_network_stop_at_the_cap(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "demo_signups_per_ip_per_day", PER_NETWORK_CAP)

    statuses = await _demo_signups_at_once(PARALLEL_SIGNUPS)

    created = (
        await db_session.execute(
            select(func.count(Workspace.id)).where(Workspace.created_via == "demo")
        )
    ).scalar_one()
    assert created <= PER_NETWORK_CAP, statuses
    assert statuses.count(200) == created


async def test_a_failed_demo_signup_gives_its_place_back(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "demo_signups_per_ip_per_day", PER_NETWORK_CAP)
    client = ConsoleClient(app)
    form = {"username": "demo-one", "password": "correct-horse-battery"}
    assert client.post("/console/signup", data=form).status_code == 200

    taken = client.post("/console/signup", data=form)
    assert taken.status_code == 400
    assert "username is taken" in taken.text

    second = client.post("/console/signup", data={**form, "username": "demo-two"})
    assert second.status_code == 200
