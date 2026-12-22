"""REQUIRE_DISPLAY=1 turns "no display, all skipped" into a failure.

Testable here because this process has no usable tkinter by design: conftest.py
swaps it for a stub, which is one of the reasons gui_tests skips itself.
"""

from unittest import mock

import pytest

from gui_tests import conftest as gui_conftest


def _collect(item: mock.Mock) -> None:
    gui_conftest.pytest_collection_modifyitems(mock.Mock(), [item])


@pytest.fixture
def item() -> mock.Mock:
    return mock.Mock(nodeid="gui_tests/test_app.py::test_something")


def test_skips_on_a_machine_without_a_display(
    item: mock.Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("REQUIRE_DISPLAY", raising=False)
    _collect(item)
    (marker,) = item.add_marker.call_args.args
    assert marker.name == "skip"


def test_fails_where_a_display_is_required(
    item: mock.Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REQUIRE_DISPLAY", "1")
    with pytest.raises(pytest.UsageError, match="tkinter is stubbed out"):
        _collect(item)


def test_a_usable_display_leaves_the_tests_alone(
    item: mock.Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REQUIRE_DISPLAY", "1")
    monkeypatch.setattr(gui_conftest, "_SKIP_REASON", None)
    _collect(item)
    item.add_marker.assert_not_called()
