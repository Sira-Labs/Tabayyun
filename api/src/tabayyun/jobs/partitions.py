"""Partitions of the run queue (spec 091, ADR-0038).

With `TABAYYUN_RUN_PARTITIONS` at 1 every job of the run queue is on `runs`. With N > 1 the
jobs of a workspace are on `runs.<k>`, `k = crc32(the workspace's id as 16 bytes) mod N`: a
workspace always lands on the same partition, an operator gives nodes to partitions with
`TABAYYUN_WORKER_QUEUES`, and one workspace's backlog holds back its own partition only.

The number of partitions is the process's (`get_settings()`), as the queue's database is:
the api and the workers must be given the same number.
"""

from __future__ import annotations

import uuid
import zlib

from tabayyun.jobs.names import RUNS_QUEUE, partition_queue
from tabayyun.settings import MAX_RUN_PARTITIONS, get_settings


def partition_of(workspace_id: uuid.UUID, partitions: int) -> int:
    """The partition of a workspace among `partitions`: stable for an id, from 0 to
    `partitions` − 1.

    Raises:
        ValueError: `partitions` is not from 1 to 16.
    """
    if not 1 <= partitions <= MAX_RUN_PARTITIONS:
        raise ValueError(f"partitions must be from 1 to {MAX_RUN_PARTITIONS}")
    return zlib.crc32(workspace_id.bytes) % partitions


def run_queue(workspace_id: uuid.UUID, partitions: int | None = None) -> str:
    """The queue the run jobs of a workspace are deferred to: `runs` with one partition, else
    the workspace's `runs.<k>`. `partitions` None reads `TABAYYUN_RUN_PARTITIONS`."""
    count = get_settings().run_partitions if partitions is None else partitions
    if count == 1:
        return RUNS_QUEUE
    return partition_queue(partition_of(workspace_id, count))
