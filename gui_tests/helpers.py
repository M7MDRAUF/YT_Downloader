"""Helpers for the real-Tk tests, importable by pytest and mypy alike."""

import tkinter as tk
from typing import Any


def cut_off(window: tk.Tk) -> list[str]:
    """The buttons and checkboxes that are shown, but not all of them can be seen."""
    window.update()
    found: list[str] = []
    stack: list[tk.Misc] = [window]
    while stack:
        widget = stack.pop()
        stack.extend(widget.winfo_children())
        if not isinstance(widget, (tk.Button, tk.Checkbutton)) or not widget.winfo_manager():
            continue
        x = widget.winfo_rootx() - window.winfo_rootx()
        y = widget.winfo_rooty() - window.winfo_rooty()
        if not (
            widget.winfo_ismapped()
            and widget.winfo_width() >= widget.winfo_reqwidth()
            and widget.winfo_height() >= widget.winfo_reqheight()
            and x >= 0 <= y
            and x + widget.winfo_width() <= window.winfo_width()
            and y + widget.winfo_height() <= window.winfo_height()
        ):
            found.append(str(widget.cget("text")))
    return found


def find_widget(root: tk.Misc, cls: type[Any], text: str) -> Any:
    """The descendant of type *cls* whose label is *text*."""
    stack: list[tk.Misc] = [root]
    while stack:
        widget = stack.pop()
        if isinstance(widget, cls) and str(widget.cget("text")) == text:
            return widget
        stack.extend(widget.winfo_children())
    raise LookupError(f"no {cls.__name__} labelled {text!r}")
