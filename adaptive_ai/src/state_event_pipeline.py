"""Single WebSocket dispatch entry with explicitly ordered state consumers."""
from __future__ import annotations

from dataclasses import dataclass
import math

from settings import now_ts, parse_ts


CONTRACT_VERSION = 2
EXPECTED_INSTALL_ORDER = (
    "manual_feedback_lifecycle",
    "candidate_shadow",
    "provenance",
    "observation",
)


@dataclass(frozen=True, slots=True)
class StateEventTiming:
    updated_time: float | None
    reported_event_time: float | None
    received_time: float

    @property
    def event_time(self):
        return self.reported_event_time or self.received_time


def state_event_timing(data, observed_time):
    """Reuse the normalized socket receipt throughout the synchronous pipeline."""
    timing = data.get('_hm_state_event_timing')
    if isinstance(timing, StateEventTiming):
        return timing
    receipt = data.get('_hm_ws_received_ts')
    if type(receipt) not in (int, float) or not math.isfinite(receipt) or not 0 < receipt <= observed_time:
        receipt = observed_time
    state = data.get('new_state') or {}
    updated = parse_ts(state.get('last_updated'))
    reported = updated if state.get('last_updated') else parse_ts(state.get('last_changed'))
    return StateEventTiming(updated, reported, float(receipt))


def state_evidence_epoch(engine):
    transport = getattr(engine, "state_event_transport", None)
    if transport is None:
        return (0, 0)
    losses = transport.checkpoint()[1]
    if engine.state_resync_urgent or losses != getattr(engine, "state_event_reconciled_gaps", 0):
        return None
    return (engine.state_resync_stats.get("urgent_requested", 0), losses)


def state_evidence_available(engine):
    return state_evidence_epoch(engine) is not None


class StateEventPipelineError(RuntimeError):
    pass


@dataclass
class _Layer:
    name: str
    handler: object
    next_handler: object


def _same_callable(left, right):
    if left is right:
        return True
    left_self, right_self = getattr(left, "__self__", None), getattr(right, "__self__", None)
    left_func, right_func = getattr(left, "__func__", None), getattr(right, "__func__", None)
    return (
        left_self is not None
        and left_self is right_self
        and left_func is not None
        and left_func is right_func
    )


def _state(engine):
    state = getattr(engine, "_state_event_pipeline_state", None)
    if state is None:
        base = getattr(engine, "on_state_changed", None)
        if not callable(base):
            raise StateEventPipelineError("engine.on_state_changed is not callable")
        state = {
            "contract_version": CONTRACT_VERSION,
            "base_handler": base,
            "top_handler": base,
            "entry": base,
            "layers": [],
            "by_name": {},
        }
        engine._state_event_pipeline_state = state
    return state


def install_state_event_wrapper(engine, name, factory):
    """Install one named wrapper around the current registered top handler."""
    name = str(name or "").strip()
    if not name:
        raise StateEventPipelineError("state-event layer name is required")
    if not callable(factory):
        raise StateEventPipelineError(f"state-event layer {name!r} factory is not callable")

    state = _state(engine)
    existing = state["by_name"].get(name)
    if existing is not None:
        return existing.handler

    current = getattr(engine, "on_state_changed", None)
    if not _same_callable(current, state["entry"]):
        raise StateEventPipelineError(
            "engine.on_state_changed was replaced outside the named state-event pipeline "
            f"before installing {name!r}"
        )

    previous = state["top_handler"]
    handler = factory(previous)
    if not callable(handler):
        raise StateEventPipelineError(
            f"state-event layer {name!r} did not return a callable handler"
        )

    if not state["layers"]:
        def dispatch(data):
            if isinstance(data, dict) and not isinstance(data.get('_hm_state_event_timing'), StateEventTiming):
                data = {**data, '_hm_state_event_timing': state_event_timing(data, now_ts())}
            return state["top_handler"](data)

        state["entry"] = engine.on_state_changed = dispatch
        engine.state_event_pipeline_snapshot = lambda: state_event_pipeline_snapshot(engine)
    layer = _Layer(name=name, handler=handler, next_handler=previous)
    state["layers"].append(layer)
    state["by_name"][name] = layer
    state["top_handler"] = handler
    return handler


def state_event_pipeline_snapshot(engine):
    state = _state(engine)
    install_order = [layer.name for layer in state["layers"]]
    return {
        "contract_version": int(state["contract_version"]),
        "install_order_inner_to_outer": install_order,
        "call_entry_order_outer_to_inner": list(reversed(install_order)),
        "registered_layers": len(install_order),
        "top_handler_registered": _same_callable(
            getattr(engine, "on_state_changed", None), state["entry"]
        ),
    }


def assert_state_event_pipeline(engine, expected=EXPECTED_INSTALL_ORDER):
    """Fail fast if the shipped event wrapper chain differs from its contract."""
    state = _state(engine)
    expected = tuple(str(name) for name in expected)
    actual = tuple(layer.name for layer in state["layers"])
    if actual != expected:
        raise StateEventPipelineError(
            "unexpected state-event install order: "
            f"expected={expected!r} actual={actual!r}"
        )
    if not _same_callable(
        getattr(engine, "on_state_changed", None), state["entry"]
    ):
        raise StateEventPipelineError(
            "engine.on_state_changed top handler was replaced outside the named pipeline"
        )

    previous = state["base_handler"]
    for layer in state["layers"]:
        if not _same_callable(layer.next_handler, previous):
            raise StateEventPipelineError(
                f"broken state-event link before layer {layer.name!r}"
            )
        previous = layer.handler
    if previous is not state["top_handler"]:
        raise StateEventPipelineError("state-event pipeline top link is inconsistent")
    return state_event_pipeline_snapshot(engine)
