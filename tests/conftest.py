import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _no_previous_create_user_attempts(monkeypatch):
    """
    posting_service.post_candidates() reads previous CREATE_USER attempts
    (repeated-failure suppression) from the database. Default every test to
    "no history" so no test ever opens a real connection; tests of the
    suppression itself pass latest_attempt_rows explicitly or re-patch this.
    """
    from app.repositories import post_log_repository

    monkeypatch.setattr(post_log_repository, "get_latest_create_user_attempt_rows", lambda application_eids: {})
