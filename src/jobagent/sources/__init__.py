"""Source adapters.

Every adapter exposes `async fetch(client, entry) -> list[Job]` (cheap: listings only). Adapters whose
listings lack the description also expose `async hydrate(client, entry, job) -> Job`, which the cycle
calls only for NEW jobs that already passed the title and location checks.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx

from ..models import Ats, CompanyEntry, Job
from . import amazon, ashby, avature, barclays, goldman, greenhouse, lever, oracle, workday

Fetcher = Callable[[httpx.AsyncClient, CompanyEntry], Awaitable[list[Job]]]
Hydrator = Callable[[httpx.AsyncClient, CompanyEntry, Job], Awaitable[Job]]

FETCHERS: dict[Ats, Fetcher] = {
    "greenhouse": greenhouse.fetch,
    "lever": lever.fetch,
    "ashby": ashby.fetch,
    "workday": workday.fetch,
    "oracle": oracle.fetch,
    "goldman": goldman.fetch,
    "barclays": barclays.fetch,
    "avature": avature.fetch,
    "amazon": amazon.fetch,
}

HYDRATORS: dict[Ats, Hydrator] = {
    "greenhouse": greenhouse.hydrate,
    "workday": workday.hydrate,
    "oracle": oracle.hydrate,
    "barclays": barclays.hydrate,
    "avature": avature.hydrate,
}
