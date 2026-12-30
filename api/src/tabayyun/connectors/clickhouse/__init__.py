"""The `clickhouse` connector (spec 092): a table of observations over ClickHouse's HTTP interface."""

from tabayyun.connectors.clickhouse.config import ClickHouseConfig, ClickHouseCredentials
from tabayyun.connectors.clickhouse.connector import ClickHouseConnector

__all__ = ["ClickHouseConfig", "ClickHouseConnector", "ClickHouseCredentials"]
