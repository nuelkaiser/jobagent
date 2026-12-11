from pathlib import Path

import pytest

from jobagent.config import load_profile
from jobagent.models import Job

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def profile():
    return load_profile(ROOT / "profile.yaml")


def make_job(title="Software Engineer", location="London, United Kingdom", description="", **kw) -> Job:
    base = dict(
        source="greenhouse", board="acme", external_id=f"{title}|{location}", company="Acme",
        title=title, url="https://example.com/job", location_raw=location, description_text=description,
    )
    base.update(kw)
    return Job(**base)
