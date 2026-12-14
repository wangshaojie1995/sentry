"""Processors choose which of an entity's events a classifier model sees.

A processor gets the events a dataset loaded, oldest first, and returns the events to classify,
oldest first. It runs before the input is cut to MAX_INPUT_CHARS, so the events it drops leave room
for the rest. Processors must be pure: no queries or I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentry.telemetry_classifiers.types import Event

type Processor = Callable[[Sequence[Event]], list[Event]]


def all_events(events: Sequence[Event]) -> list[Event]:
    return list(events)


def user_and_assistant_messages(events: Sequence[Event]) -> list[Event]:
    return [event for event in events if event["role"] in ("user", "assistant")]
