"""A fake AWS IoT SiteWise for the `sitewise` connector tests (spec 092).

`FakeSiteWise.handler` is an `httpx.MockTransport` handler for the two endpoints of a region,
told apart by the Host header: the control plane (`api.iotsitewise.…`), which serves
`ListTimeSeries` (`GET /timeseries/`), and the data plane (`data.iotsitewise.…`), which serves
`GetAssetPropertyValueHistory` (`GET /properties/history`). The time series are those of
`fixtures/connectors/sitewise/time_series.json`; their values are described in `history.json`
and generated (`connector_fakes.generated`).

**Signature.** Every request is checked as AWS checks it: the access key id, the credential
scope (date, region, `iotsitewise`), that `host` and `x-amz-date` are signed (and
`x-amz-security-token` when the key is temporary), and the signature itself, computed with
`tabayyun.connectors.aws_sigv4` (which `test_aws_sigv4.py` holds against AWS's published
examples) from the request as it arrived: its Host header, its path and its query. With
`now` set, a request signed more than five minutes from it is refused. A request that fails
is answered with the error AWS answers and kept in `refused`.

**ListTimeSeries.** `aliasPrefix`, `maxResults` (1 to 250) and `nextToken`; pages of
`list_page` of its own when that is set. The answer's key is `TimeSeriesSummaries`.

**GetAssetPropertyValueHistory.** A property by `propertyAlias` or by `assetId` and
`propertyId`; `startDate` (exclusive) and `endDate` (inclusive) in seconds of Unix epoch
time, anything else being a validation error; `qualities` with exactly one item (more are a
validation error; without it the values of every quality are returned); `timeOrdering`
(ascending unless `DESCENDING` is asked for); `maxResults` (1 to 20 000) and `nextToken`;
pages of `max_page` of its own when that is set. A value is compared with the bounds by its
whole instant, seconds and nanoseconds.

`fail` makes every answer one of `errors.json`; `down` makes both endpoints unreachable;
`malformed` answers 200 with something that is not JSON.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from connector_fakes import SECOND_NS, generated, load, policy
from tabayyun.connectors import NetPolicy, aws_sigv4
from tabayyun.connectors.aws_sigv4 import AwsCredentials

REGION = "eu-central-1"
API_HOST = f"api.iotsitewise.{REGION}.amazonaws.com"
DATA_HOST = f"data.iotsitewise.{REGION}.amazonaws.com"
# The example access key of AWS's own documentation (IAM User Guide, "Managing access keys").
ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"
SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
SESSION_TOKEN = "fixture-only-session-token"
CONFIG = {"region": REGION, "requests_per_second": 50}
CREDENTIALS = {"access_key_id": ACCESS_KEY_ID, "secret_access_key": SECRET_ACCESS_KEY}
PRESSURE, RUNNING, STARTS, STATE = (
    "/plant/pump1/pressure",
    "/plant/pump1/running",
    "/plant/pump1/starts",
    "/plant/pump1/state",
)
SPACED = "/site b/tank 2/level %"
ID_PAIR = "a1b2c3d4-5678-90ab-cdef-11111111aaaa/a1b2c3d4-5678-90ab-cdef-22222222eeee"
AUTHORIZATION = re.compile(
    r"^AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/([^/]+)/aws4_request, "
    r"SignedHeaders=([a-z0-9;-]+), Signature=([0-9a-f]{64})$"
)
MAX_SKEW = timedelta(minutes=5)


def parse_date(text: str | None) -> int | None:
    """A `startDate` or `endDate` in seconds of Unix epoch time; None for anything else."""
    return int(text) if text is not None and re.fullmatch(r"-?\d+", text) else None


class FakeSiteWise:
    """SiteWise of one account and region; see the module docstring."""

    def __init__(self, *, session_token: str | None = None) -> None:
        self.session_token = session_token
        self.requests: list[httpx.Request] = []
        self.refused: list[str] = []
        self.problems: list[str] = []
        self.errors = load("sitewise", "errors.json")
        self.summaries = load("sitewise", "time_series.json")
        self.history: dict[str, list[dict[str, Any]]] = {}
        for key, spec in load("sitewise", "history.json").items():
            special = spec.get("special", {})
            variant = spec.get("variant", "doubleValue")
            values = []
            for index, ts, value in generated(spec):
                item = special.get(str(index), {})
                typed: Any = value
                if variant == "booleanValue":
                    typed = value >= 0
                elif variant == "integerValue":
                    typed = int(round(value))
                elif variant == "stringValue":
                    typed = "RUNNING" if index % 2 == 0 else "STOPPED"
                values.append(
                    {
                        "value": {variant: typed},
                        "timestamp": {"timeInSeconds": ts // SECOND_NS, "offsetInNanos": ts % SECOND_NS},
                        "quality": item.get("quality", "GOOD"),
                    }
                )
            self.history[key] = values
        self.history_requests = 0
        self.max_page: int | None = None
        self.list_page: int | None = None
        self.now: datetime | None = None
        self.fail: str | None = None
        self.down = False
        self.malformed = False

    # Transport

    def handler(self, request: httpx.Request) -> httpx.Response:
        """The MockTransport entry point."""
        if self.down:
            raise httpx.ConnectError("connection refused")
        self.requests.append(request)
        if self.fail is not None:
            return self._error(self.fail)
        refusal = self._signature_refusal(request)
        if refusal is not None:
            self.refused.append(refusal)
            return self._error(refusal)
        if self.malformed:
            return httpx.Response(200, text="<html>maintenance</html>")
        host, path = request.headers["host"], request.url.path
        if request.method == "GET" and (host, path) == (API_HOST, "/timeseries/"):
            return self._list(request.url.params)
        if request.method == "GET" and (host, path) == (DATA_HOST, "/properties/history"):
            return self._history(request.url.params)
        self.problems.append(f"{request.method} {host}{path}")
        return httpx.Response(
            404, json={"message": "Not Found"}, headers={"x-amzn-ErrorType": "UnknownOperationException"}
        )

    def _error(self, name: str, message: str | None = None) -> httpx.Response:
        spec = self.errors[name]
        body = spec["body"] if message is None else {"message": message}
        return httpx.Response(spec["status"], json=body, headers={"x-amzn-ErrorType": spec["type"]})

    def _signature_refusal(self, request: httpx.Request) -> str | None:
        """The name of the error AWS would answer to this request's signature, or None."""
        match = AUTHORIZATION.match(request.headers.get("authorization", ""))
        stamp = request.headers.get("x-amz-date", "")
        if match is None or not re.fullmatch(r"\d{8}T\d{6}Z", stamp):
            return "invalid_signature"
        key_id, date, region, service, signed, _ = match.groups()
        if key_id != ACCESS_KEY_ID:
            return "unrecognized_client"
        at = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        wanted = ["host", "x-amz-date"]
        if self.session_token is not None:
            if request.headers.get("x-amz-security-token") != self.session_token:
                return "unrecognized_client"
            wanted.append("x-amz-security-token")
        elif "x-amz-security-token" in request.headers:
            return "unrecognized_client"
        if (date, region, service) != (stamp[:8], REGION, "iotsitewise") or signed.split(";") != wanted:
            return "invalid_signature"
        if self.now is not None and abs(at - self.now) > MAX_SKEW:
            return "invalid_signature"
        target = request.url.raw_path.decode("ascii")
        path, _, query = target.partition("?")
        expected = aws_sigv4.sign(
            request.method,
            request.headers["host"],
            path,
            query,
            credentials=AwsCredentials(ACCESS_KEY_ID, SECRET_ACCESS_KEY, self.session_token),
            region=REGION,
            service="iotsitewise",
            now=at,
        )
        return None if expected["Authorization"] == request.headers["authorization"] else "invalid_signature"

    # Operations

    @staticmethod
    def _token(value: dict[str, Any]) -> str:
        # A token with `+`, `/` and `=` in it, as AWS's are: it has to survive the query string.
        return base64.b64encode(json.dumps(value).encode()).decode() + "+/=="

    @staticmethod
    def _read_token(token: str) -> dict[str, Any]:
        decoded: dict[str, Any] = json.loads(base64.b64decode(token.removesuffix("+/==")))
        return decoded

    def _list(self, params: httpx.QueryParams) -> httpx.Response:
        size = int(params.get("maxResults", 50))
        if not 1 <= size <= 250:
            return self._error("invalid_request")
        prefix = params.get("aliasPrefix", "")
        found = [s for s in self.summaries if not prefix or str(s.get("alias", "")).startswith(prefix)]
        first = self._read_token(params["nextToken"])["i"] if "nextToken" in params else 0
        page = size if self.list_page is None else min(size, self.list_page)
        body: dict[str, Any] = {"TimeSeriesSummaries": found[first : first + page]}
        if first + page < len(found):
            body["nextToken"] = self._token({"i": first + page})
        return httpx.Response(200, json=body)

    def _history(self, params: httpx.QueryParams) -> httpx.Response:
        self.history_requests += 1
        if "propertyAlias" in params:
            key = params["propertyAlias"]
        else:
            key = f"{params.get('assetId')}/{params.get('propertyId')}"
        size = int(params.get("maxResults", 100))
        if not 1 <= size <= 20_000:
            return self._error("invalid_request")
        if key not in self.history:
            return self._error("resource_not_found")
        start, end = parse_date(params.get("startDate")), parse_date(params.get("endDate"))
        if start is None or end is None:
            self.problems.append("a history request whose dates are not epoch seconds")
            return self._error("invalid_request", "startDate and endDate must be seconds in Unix epoch time")
        qualities = params.get_list("qualities")
        if len(qualities) > 1 or any(q not in ("GOOD", "BAD", "UNCERTAIN") for q in qualities):
            self.problems.append(f"a history request with qualities {qualities}")
            return self._error(
                "invalid_request",
                "1 validation error detected: Value at 'qualities' failed to satisfy constraint: "
                "Member must have length less than or equal to 1",
            )
        values = []
        for v in self.history[key]:
            at = v["timestamp"]["timeInSeconds"] * SECOND_NS + v["timestamp"].get("offsetInNanos", 0)
            if start * SECOND_NS < at <= end * SECOND_NS and (
                not qualities or v.get("quality", "GOOD") in qualities
            ):
                values.append(v)
        if params.get("timeOrdering") == "DESCENDING":
            values.reverse()
        first = 0
        if "nextToken" in params:
            token = self._read_token(params["nextToken"])
            if token.get("key") != key:
                self.problems.append("a token of another property")
                return self._error("invalid_request", "Invalid nextToken")
            first = token["i"]
        page = size if self.max_page is None else min(size, self.max_page)
        body: dict[str, Any] = {"assetPropertyValueHistory": values[first : first + page]}
        if first + page < len(values):
            body["nextToken"] = self._token({"key": key, "i": first + page})
        return httpx.Response(200, json=body)


def net_policy(fake: FakeSiteWise, **kwargs: Any) -> NetPolicy:
    """A policy resolving the fake's two hosts to a public address, over the fake's transport."""
    return policy(fake.handler, [API_HOST, DATA_HOST], **kwargs)
