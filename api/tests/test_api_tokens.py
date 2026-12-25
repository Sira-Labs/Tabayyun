"""API tokens without a database (spec 087): the token's shape, its hash, the header that
makes a token request, the role a token's request holds, the bounds of an expiry, and which
routes a token may reach at all."""

from __future__ import annotations

import uuid
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends

from tabayyun.auth import api_tokens
from tabayyun.auth.tokens import token_hash
from tabayyun.authz import (
    Action,
    PersonReadScope,
    PersonWriteScope,
    Principal,
    ReadScope,
    Scope,
    WorkspaceRole,
    WriteScope,
    allows,
    get_principal,
    require,
    route_open_to_tokens,
)
from tabayyun.authz.roles import TOKEN_ACTIONS, TOKEN_ROLES, capped
from tabayyun.services import api_tokens as service
from tabayyun.services.admin.errors import InvalidError
from tabayyun.settings import Settings

# Not a secret: the key of the hashes these tests make.
KEY = "test-key-of-no-install"
SHAPED = "tby_AAAAAAAA_" + "A" * 43


def test_a_new_token_has_the_spec_shape_and_only_its_hash_is_kept():
    made = api_tokens.new_api_token(KEY)
    # By position: the prefix and the secret may themselves hold `_`.
    assert made.token[:4] == "tby_" and made.token[12] == "_" and len(made.token) == 4 + 8 + 1 + 43
    prefix, secret = made.token[4:12], made.token[13:]
    assert secret.startswith(prefix) and made.prefix == prefix
    assert api_tokens.well_formed(made.token)
    assert made.token_hash == token_hash(KEY, made.token) and len(made.token_hash) == 32
    # The hash is keyed: another key gives another hash, and neither holds the token.
    assert api_tokens.api_token_hash("another-key", made.token) != made.token_hash
    assert made.token.encode() not in made.token_hash
    assert api_tokens.new_api_token(KEY).token_hash != made.token_hash


@pytest.mark.parametrize(
    "value",
    [
        "",
        "tby",
        "tby__",
        SHAPED[:-1],
        SHAPED + "A",
        SHAPED.replace("tby", "TBY"),
        SHAPED.replace("tby_", "tbx_"),
        "tby_AAAAAAAA_" + "A" * 42 + "=",
        "tby_AAAAAAAA_" + "A" * 42 + "\n",
        " " + SHAPED,
        # The prefix is the start of the secret part, not anything of its length.
        "tby_BBBBBBBB_" + "A" * 43,
        # A share link's token and a session's have another shape.
        "A" * 43,
    ],
)
def test_other_shapes_are_not_tokens(value):
    assert not api_tokens.well_formed(value)


def test_a_well_formed_token():
    assert api_tokens.well_formed(SHAPED)
    assert api_tokens.well_formed("tby_a-_9Zb0c_a-_9Zb0c" + "x" * 35)


@pytest.mark.parametrize(
    ("header", "value"),
    [
        (None, None),
        ("", None),
        ("Basic dXNlcjpwYXNz", None),
        ("Bearerx abc", None),
        ("Token abc", None),
        # `Bearer` in any case is a token request, whatever follows, also nothing.
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("BEARER   abc  ", "abc"),
        ("  Bearer abc", "abc"),
        ("Bearer", ""),
        ("Bearer ", ""),
        ("Bearer a b", "a b"),
    ],
)
def test_the_bearer_header(header, value):
    assert api_tokens.bearer_value(header) == value


ROLES = [None, *WorkspaceRole]
RANK = {None: 0, WorkspaceRole.VIEWER: 1, WorkspaceRole.EDITOR: 2, WorkspaceRole.ADMIN: 3}


@pytest.mark.parametrize("account", ROLES)
@pytest.mark.parametrize("token", list(WorkspaceRole))
def test_a_request_holds_the_lower_of_the_account_role_and_the_token_role(account, token):
    held = capped(account, token)
    if account is None or token is WorkspaceRole.ADMIN:
        # No role stays none, and a token is never an admin's: such a cap gives nothing.
        assert held is None
    else:
        assert RANK[held] == min(RANK[account], RANK[token])
    # Whatever the two are, a token's request never holds admin and never manages.
    assert held is not WorkspaceRole.ADMIN
    assert not allows(held, Action.MANAGE)


def test_what_a_token_may_ever_do():
    assert TOKEN_ACTIONS == {Action.READ, Action.WRITE}
    assert TOKEN_ROLES == (WorkspaceRole.VIEWER, WorkspaceRole.EDITOR)


@pytest.mark.parametrize(
    ("value", "role"), [("viewer", WorkspaceRole.VIEWER), ("editor", WorkspaceRole.EDITOR)]
)
def test_the_roles_an_account_or_a_token_may_have(value, role):
    assert service.token_role(value) is role


@pytest.mark.parametrize("value", ["admin", "owner", "member", "", "Viewer", "viewer "])
def test_other_roles_are_refused(value):
    with pytest.raises(InvalidError) as refused:
        service.token_role(value)
    assert refused.value.code == "invalid_role" and refused.value.status == 422


POLICY = service.TokenPolicy(secret=KEY, default_days=90, max_days=366)


@pytest.mark.parametrize(("days", "expected"), [(None, 90), (1, 1), (90, 90), (366, 366)])
def test_expiry_within_the_bounds(days, expected):
    assert service.lifetime(days, POLICY).days == expected


@pytest.mark.parametrize("days", [0, -1, 367, 10_000])
def test_expiry_outside_the_bounds(days):
    with pytest.raises(InvalidError) as refused:
        service.lifetime(days, POLICY)
    assert refused.value.code == "invalid_expiry"


def test_the_settings_of_a_token_life():
    settings = Settings(env="test")
    assert (settings.api_token_default_days, settings.api_token_max_days) == (90, 366)
    assert Settings(env="test", api_token_max_days=30, api_token_default_days=30).api_token_max_days == 30
    with pytest.raises(ValueError, match="api_token_default_days"):
        Settings(env="test", api_token_max_days=30)
    with pytest.raises(ValueError):
        Settings(env="test", api_token_default_days=0)


async def through(scope: ReadScope) -> Scope:
    """A dependency of its own that authorises through `require()`: the route that uses it
    is open as if it named `require()` itself."""
    return scope


def _route(router: APIRouter, name: str):
    return next(r for r in router.routes if getattr(r, "name", None) == name)


def test_only_a_require_that_a_token_may_pass_opens_a_route():
    """The default is refusal: a route is open to a token through `require()` with an action
    a token may perform, and through nothing else."""
    router = APIRouter()

    @router.get("/read")
    async def read(scope: ReadScope) -> None: ...

    @router.post("/write")
    async def write(scope: WriteScope) -> None: ...

    @router.post("/manage")
    async def manage(scope: Annotated[Scope, Depends(require(Action.MANAGE))]) -> None: ...

    @router.get("/person-read")
    async def person_read(scope: PersonReadScope) -> None: ...

    @router.post("/person-write")
    async def person_write(scope: PersonWriteScope) -> None: ...

    @router.get("/principal")
    async def principal(who: Annotated[Principal, Depends(get_principal)]) -> None: ...

    @router.get("/nothing")
    async def nothing() -> None: ...

    @router.get("/nested")
    async def nested(scope: Annotated[Scope, Depends(through)]) -> None: ...

    opened = {r.name for r in router.routes if route_open_to_tokens(r)}
    assert opened == {"read", "write", "nested"}
    # What is no route of the api's own is closed too.
    assert not route_open_to_tokens(None) and not route_open_to_tokens(object())


def test_manage_stays_closed_even_when_a_route_says_otherwise():
    """`tokens=True` is the default and does not open an action a token may not perform."""
    router = APIRouter()

    @router.post("/manage")
    async def manage(scope: Annotated[Scope, Depends(require(Action.MANAGE, tokens=True))]) -> None: ...

    assert not route_open_to_tokens(_route(router, "manage"))


def test_a_principal_without_a_token_has_no_grant():
    assert Principal(user_id=uuid.uuid4(), org_id=uuid.uuid4()).grant is None
