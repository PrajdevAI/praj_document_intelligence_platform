"""SFN stage handlers.

Importing this package auto-registers every stage handler with
``praj.workflow.stage_dispatcher``. Each handler lives in its own module;
the dispatcher is the only public entrypoint.
"""
from __future__ import annotations

from . import (  # noqa: F401
    arrival,
    classify,
    enqueue_review,
    export_evidence,
    extract,
    parse,
    persist,
    recover,
    verify,
)
