"""Test-only copies of phone-side modules, used by the fake Control API.

`ui_control.py` and `viewport.py` come from the Control API in
lehelkovach/redroid-cloud-phone (`api/`). The orchestrator never imports them;
only `tests/fixtures/fake_control.py` does, so the fake phone answers the way a
real one would. If the real Control API changes its UI or viewport output,
refresh these copies.
"""
