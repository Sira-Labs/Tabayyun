"""A fake Cognite Data Fusion project and identity provider for the `cognite` connector tests
(spec 092).

`FakeCognite.handler` is an `httpx.MockTransport` handler for two hosts, told apart by the
Host header: the identity provider's token endpoint and the CDF cluster. The time series are
those of `fixtures/connectors/cognite/timeseries.json`; their datapoints are described in
`datapoints.json` and generated (`connector_fakes.generated`).

**Token endpoint.** `POST` of a form with `grant_type=client_credentials`, the client's id and
secret and the scope. It issues `fake-token-1`, `fake-token-2`, …, valid until `revoke()` is
called (CDF then answers 401 to them) and counted in `tokens_issued`; `expires_in` is the
lifetime it names. A wrong client is answered as Microsoft Entra ID answers one.

**CDF.** Every request needs a token that is valid. It serves
`GET /api/v1/projects/{project}/timeseries`, `POST …/timeseries/search`,
`POST …/timeseries/byids` and `POST …/timeseries/data/list`, and keeps what a request should
not have done in `problems`. `data/list` honours `start` (inclusive) and `end` (exclusive) in
ms, `limit`, the item's `cursor` and `ignoreUnknownIds`. `includeStatus`,
`ignoreBadDataPoints` and `treatUncertainAsBad` are read per item, else from the top level,
else CDF's defaults apply (no status, bad datapoints left out, uncertain ones counted as bad),
so a request without them loses its bad and uncertain datapoints. It refuses more than 100 items and
a sum of limits over 100 000, and pages by `max_page` datapoints of its own when that is set.
A good datapoint carries no status.

`fail` makes every CDF answer one of `errors.json`; `token_fail` the token endpoint's;
`down` makes both unreachable; `malformed` answers 200 with something that is not JSON.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

import httpx

from connector_fakes import generated, load, policy
from tabayyun.connectors import NetPolicy

CDF_HOST = "api.cognitedata.com"
IDP_HOST = "login.example.com"
PROJECT = "plant-a"
TOKEN_URL = f"https://{IDP_HOST}/00000000-0000-0000-0000-000000000000/oauth2/v2.0/token"
CLIENT_ID = "11111111-2222-3333-4444-555555555555"
CLIENT_SECRET = "fixture-only-client-secret"
CONFIG = {
    "base_url": f"https://{CDF_HOST}",
    "project": PROJECT,
    "token_url": TOKEN_URL,
    "requests_per_second": 50,
}
CREDENTIALS = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
FLOW, LEVEL, RUNNING, STATE = "plant:FIC101.PV", "plant:LIC201.PV", "plant:PMP301.RUN", "plant:PMP301.STATE"
ROOT = f"/api/v1/projects/{PROJECT}"
MS_NS = 1_000_000
MAX_ITEMS = 100
MAX_RAW = 100_000
BAD, UNCERTAIN = 2, 1


def severity(status: Mapping[str, Any] | None) -> int:
    """0 good, 1 uncertain, 2 bad: the two top bits of an OPC UA status code, else the symbol."""
    if status is None:
        return 0
    if "code" in status:
        return min((int(status["code"]) >> 30) & 3, 2)
    return 2 if status["symbol"].startswith("Bad") else 1 if status["symbol"].startswith("Uncertain") else 0


class FakeCognite:
    """One CDF project and its identity provider; see the module docstring."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.problems: list[str] = []
        self.errors = load("cognite", "errors.json")
        self.series = {t["externalId"]: t for t in load("cognite", "timeseries.json") if "externalId" in t}
        self.all_series = load("cognite", "timeseries.json")
        self.datapoints: dict[str, list[dict[str, Any]]] = {}
        for external_id, spec in load("cognite", "datapoints.json").items():
            special = spec.get("special", {})
            strings = spec.get("strings")
            points = []
            for index, ts, value in generated(spec):
                point: dict[str, Any] = {"timestamp": ts // MS_NS}
                point["value"] = strings[index % len(strings)] if strings else value
                item = special.get(str(index), {})
                if "value" in item and item["value"] is None:
                    del point["value"]
                elif "value" in item:
                    point["value"] = item["value"]
                if "status" in item:
                    point["status"] = item["status"]
                points.append(point)
            self.datapoints[external_id] = points
        self.valid_tokens: set[str] = set()
        self.tokens_issued = 0
        self.expires_in: Any = 3599
        self.data_requests = 0
        self.max_page: int | None = None
        self.fail: str | None = None
        self.token_fail: str | None = None
        self.down = False
        self.malformed = False

    def revoke(self) -> None:
        """Every token issued so far stops being valid."""
        self.valid_tokens.clear()

    # Transport

    def handler(self, request: httpx.Request) -> httpx.Response:
        """The MockTransport entry point."""
        if self.down:
            raise httpx.ConnectError("connection refused")
        self.requests.append(request)
        host = request.headers["host"]
        if host == IDP_HOST:
            return self._token(request)
        if host != CDF_HOST:
            self.problems.append(f"a request to {host}")
            return httpx.Response(404)
        if self.fail is not None:
            return self._error(self.fail)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.valid_tokens:
            return self._error("unauthorized")
        if self.malformed:
            return httpx.Response(200, text="<html>maintenance</html>")
        path = request.url.path
        if not path.startswith(ROOT + "/"):
            return self._error("forbidden")
        route = path.removeprefix(ROOT + "/")
        if request.method == "GET" and route == "timeseries":
            limit = int(request.url.params.get("limit", 100))
            return httpx.Response(200, json={"items": self.all_series[:limit]})
        if request.method != "POST":
            self.problems.append(f"{request.method} {path}")
            return httpx.Response(405, json={"error": {"code": 405, "message": "Method not allowed"}})
        body = json.loads(request.content)
        if route == "timeseries/search":
            return self._search(body)
        if route == "timeseries/byids":
            return self._by_ids(body)
        if route == "timeseries/data/list":
            return self._data(body)
        self.problems.append(f"no fake route for {path}")
        return httpx.Response(404, json={"error": {"code": 404, "message": "Not found"}})

    def _error(self, name: str) -> httpx.Response:
        spec = self.errors[name]
        return httpx.Response(spec["status"], json=spec["body"])

    def _token(self, request: httpx.Request) -> httpx.Response:
        if self.token_fail is not None:
            return self._error(self.token_fail)
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.method != "POST" or request.url.path != httpx.URL(TOKEN_URL).path:
            self.problems.append(f"token request {request.method} {request.url.path}")
            return httpx.Response(404)
        if request.headers.get("content-type") != "application/x-www-form-urlencoded":
            self.problems.append("token request that is not a form")
        if form.get("grant_type") != "client_credentials" or not form.get("scope"):
            return httpx.Response(400, json={"error": "invalid_request", "error_description": "bad grant"})
        if (form.get("client_id"), form.get("client_secret")) != (CLIENT_ID, CLIENT_SECRET):
            return self._error("invalid_client")
        self.tokens_issued += 1
        token = f"fake-token-{self.tokens_issued}"
        self.valid_tokens.add(token)
        return httpx.Response(
            200, json={**load("cognite", "token.json"), "access_token": token, "expires_in": self.expires_in}
        )

    # CDF routes

    def _search(self, body: Mapping[str, Any]) -> httpx.Response:
        query = str(body.get("search", {}).get("query", "")).lower()
        limit = int(body.get("limit", 100))
        if not 1 <= limit <= 1000:
            return self._error("bad_request")
        found = [
            t
            for t in self.all_series
            if query in str(t.get("name", "")).lower() or query in str(t.get("description", "")).lower()
        ]
        return httpx.Response(200, json={"items": found[:limit]})

    def _by_ids(self, body: Mapping[str, Any]) -> httpx.Response:
        items = body["items"]
        if not 1 <= len(items) <= 1000:
            return self._error("bad_request")
        missing = [i for i in items if i.get("externalId") not in self.series]
        if missing and not body.get("ignoreUnknownIds"):
            return self._error("missing_ids")
        return httpx.Response(
            200, json={"items": [self.series[i["externalId"]] for i in items if i not in missing]}
        )

    def _data(self, body: Mapping[str, Any]) -> httpx.Response:
        self.data_requests += 1
        items = body["items"]
        limit = int(body.get("limit", 100))
        if not 1 <= len(items) <= MAX_ITEMS or limit < 1 or limit * len(items) > MAX_RAW:
            self.problems.append(f"a datapoints request over CDF's limits: {len(items)} items, limit {limit}")
            return self._error("bad_request")
        missing = [i for i in items if i.get("externalId") not in self.series]
        if missing and not body.get("ignoreUnknownIds"):
            return self._error("missing_ids")
        start, end = int(body["start"]), int(body["end"])
        page = limit if self.max_page is None else min(limit, self.max_page)
        out = []
        for item in items:
            external_id = item.get("externalId")
            if external_id not in self.series:
                continue
            series = self.series[external_id]
            # An item's own field, else the top-level one, else CDF's default.
            include_status = item.get("includeStatus", body.get("includeStatus", False))
            ignore_bad = item.get("ignoreBadDataPoints", body.get("ignoreBadDataPoints", True))
            uncertain_as_bad = item.get("treatUncertainAsBad", body.get("treatUncertainAsBad", True))
            after = start
            if item.get("cursor"):
                cursor = json.loads(base64.urlsafe_b64decode(item["cursor"]))
                if cursor["id"] != external_id:
                    self.problems.append("a cursor of another time series")
                    return self._error("bad_request")
                after = int(cursor["from"])
            wanted = []
            for point in self.datapoints[external_id]:
                if not after <= point["timestamp"] < end:
                    continue
                level = severity(point.get("status"))
                counts_as_bad = level == BAD or (level == UNCERTAIN and uncertain_as_bad)
                if ignore_bad and counts_as_bad:
                    continue
                if not include_status:
                    point = {k: v for k, v in point.items() if k != "status"}
                elif level == UNCERTAIN and uncertain_as_bad:
                    point = {**point, "status": {"code": 0x80000000, "symbol": "Bad"}}
                wanted.append(point)
            answer: dict[str, Any] = {
                "id": series["id"],
                "externalId": external_id,
                "isString": series["isString"],
                "isStep": series["isStep"],
                "datapoints": wanted[:page],
            }
            if "unit" in series:
                answer["unit"] = series["unit"]
            if len(wanted) > page:
                cursor = {"id": external_id, "from": wanted[page]["timestamp"]}
                answer["nextCursor"] = base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode()
            out.append(answer)
        return httpx.Response(200, json={"items": out})


def net_policy(fake: FakeCognite, **kwargs: Any) -> NetPolicy:
    """A policy resolving the fake's two hosts to a public address, over the fake's transport."""
    return policy(fake.handler, [CDF_HOST, IDP_HOST], **kwargs)
