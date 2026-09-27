"""Helpers for the real-Tk tests, importable by pytest and mypy alike."""

import tkinter as tk
from typing import Any


def find_widget(root: tk.Misc, cls: type[Any], text: str) -> Any:
    """The descendant of type *cls* whose label is *text*."""
    stack: list[tk.Misc] = [root]
    while stack:
        widget = stack.pop()
        if isinstance(widget, cls) and str(widget.cget("text")) == text:
            return widget
        stack.extend(widget.winfo_children())
    raise LookupError(f"no {cls.__name__} labelled {text!r}")
