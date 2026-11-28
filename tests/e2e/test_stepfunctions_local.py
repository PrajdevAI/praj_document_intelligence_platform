"""E2E placeholder — real Step Functions execution via SFN Local.

This file is intentionally scaffold-only. The real test requires AWS
StepFunctions Local running in Docker (see docker/docker-compose.yml:
`stepfunctions-local` service, port 8083) and the real ASL definition
registered against that endpoint. Operator runs this manually with
``docker compose up stepfunctions-local`` before ``pytest tests/e2e``.

Why a placeholder: the dispatcher-chain integration test
(``tests/integration/test_dispatcher_chain.py``) covers every handler
and the dispatcher boundary. What it cannot cover is SFN-side state
transitions, Retry/Catch, and ``waitForTaskToken`` -- those need a real
state machine. This file is where that scaffold lands when the operator
wires it up.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


@pytest.mark.skip(reason="requires AWS StepFunctions Local; operator runs with docker up")
def test_full_pipeline_against_stepfunctions_local():
    """Scaffold only -- see module docstring."""
    raise NotImplementedError("operator-wired")
