"""Versioned, bounded probabilistic room belief and anonymous movement model.

RoomBeliefModel v2 is the Stage-08 successor of SharedHomeStateModel. It keeps room
occupancy beliefs separate from anonymous movement hypotheses, exposes uncertainty and
observability, and never derives a person identity from binary sensors. The same class is
used by live runtime, bootstrap and causal as-of replay.

Only learned statistics/calibration are serialized. Live sensor values, current ON states,
arrivals and movement hypotheses are intentionally not restored after restart.
"""
from __future__ import annotations

import copy
import math
import threading
from collections import deque


# Stable legacy policy feature slots. New RoomBelief metadata is additive and therefore
# cannot reinterpret already persisted model vectors.
FEATURE_NAMES = (
    'occupancy_now', 'occupancy_in_1s', 'occupancy_in_3s', 'occupancy_in_5s',
    'arrival_probability', 'departure_probability', 'trajectory_confidence',
)

ROLE_PARAMS = {
    'pir': dict(active=1.0, stale_after=20.0, half_life=18.0, observability=.60,
                movement=.70, semantics='event_presence'),
    'radar_occupancy': dict(active=1.0, stale_after=120.0, half_life=240.0,
                            observability=.96, movement=1.0, semantics='stationary_occupancy'),
    'occupancy_binary': dict(active=1.0, stale_after=90.0, half_life=180.0,
                             observability=.82, movement=1.0, semantics='binary_occupancy'),
    'radar_activity': dict(active=.30, stale_after=4.0, half_life=5.0, observability=.35,
                           movement=.20, semantics='activity_likelihood'),
    # Distance channels are local context/availability evidence, never occupancy proof.
    # Keep observability deliberately below the known-room threshold even when fresh.
    'radar_distance': dict(active=0.0, stale_after=4.0, half_life=5.0, observability=.10,
                           movement=0.0, semantics='distance_context'),
    'auxiliary_probability': dict(active=1.0, stale_after=20.0, half_life=30.0,
                                  observability=.55, movement=.25,
                                  semantics='probability_like_score'),
    'tracker': dict(active=.95, stale_after=180.0, half_life=300.0, observability=.75,
                    movement=.55, semantics='aggregate_tracker'),
    'door': dict(active=0.0, stale_after=5.0, half_life=5.0, observability=.15,
                 movement=.35, semantics='transition_only'),
    'boundary_signal': dict(active=0.0, stale_after=5.0, half_life=5.0,
                            observability=.08, movement=.55,
                            semantics='explicit_boundary_transition_only'),
    'reliability_context': dict(active=0.0, stale_after=90.0, half_life=180.0,
                                observability=0.0, movement=0.0,
                                semantics='source_reliability_context_only'),
    'auxiliary': dict(active=.20, stale_after=10.0, half_life=15.0, observability=.25,
                      movement=.10, semantics='auxiliary_likelihood'),
}


class RoomBeliefModel:
    VERSION = 2
    LEGACY_VERSION = 1
    TIME_CONTRACT_VERSION = 2
    MAX_AREAS = 128
    MAX_CONTEXTS = 2048
    MAX_HYPOTHESES = 8
    MAX_SOURCES = 4096
    GAP = 30.0
    MIN_HYPOTHESIS_MASS = .08
    BOUNDARY_HINT_TTL = 8.0
    BOUNDARY_HINT_HALF_LIFE = 3.0

    def __init__(self, half_life_days=45, raw=None):
        self.half_life = max(1.0, float(half_life_days)) * 86400
        self.graph = {}
        self.dwell = {}
        self.calibration = self._empty_calibration()
        self.values = {}
        self.sources = {}
        self.area_sources = {}
        # Compatibility/debug surface only. Hypotheses, not this deque, are authoritative.
        self.arrivals = deque(maxlen=8)
        self.hypotheses = []
        # Explicitly mapped boundary precursors are runtime-only arrival evidence.
        # They never set occupancy_now and are never serialized/restored.
        self.boundary_hints = deque(maxlen=16)
        self.pending = None
        self.updated = 0
        self.last_ts = 0.0
        self.last_decay_ts = 0.0
        self.revision = 0
        self.routing_revision = 0
        self.migrated_from = None
        self.time_contract_loaded = self.TIME_CONTRACT_VERSION
        self.lock = threading.RLock()
        self._load_checkpoint(raw)
        self.routing_revision += bool(self.graph)

    @staticmethod
    def _empty_calibration():
        return {
            'count': 0,
            'sum_brier': 0.0,
            'bins': [dict(count=0, sum_prediction=0.0, sum_observed=0.0) for _ in range(5)],
        }

    def _load_checkpoint(self, raw):
        if not isinstance(raw, dict):
            return
        version = int(raw.get('version') or 0)
        if version not in (self.LEGACY_VERSION, self.VERSION):
            return
        self.migrated_from = self.LEGACY_VERSION if version == self.LEGACY_VERSION else None
        self.time_contract_loaded = int(raw.get('time_contract_version') or 1)
        for row in raw.get('graph', [])[:self.MAX_CONTEXTS]:
            try:
                key = tuple(str(x) for x in row['context'])
                self.graph[key] = {
                    'ts': float(row['ts']),
                    'outcomes': {str(k): [float(x) for x in v]
                                 for k, v in row['outcomes'].items()},
                }
            except (KeyError, TypeError, ValueError):
                continue
        for area, row in list((raw.get('dwell') or {}).items())[:self.MAX_AREAS]:
            try:
                self.dwell[str(area)] = {
                    'ts': float(row['ts']),
                    'outcomes': {str(k): [float(x) for x in v]
                                 for k, v in row['outcomes'].items()},
                }
            except (KeyError, TypeError, ValueError):
                continue
        if version == self.VERSION and isinstance(raw.get('calibration'), dict):
            source = raw['calibration']
            self.calibration = self._empty_calibration()
            self.calibration['count'] = int(source.get('count') or 0)
            self.calibration['sum_brier'] = float(source.get('sum_brier') or 0.0)
            for idx, row in enumerate((source.get('bins') or [])[:5]):
                self.calibration['bins'][idx] = {
                    'count': int(row.get('count') or 0),
                    'sum_prediction': float(row.get('sum_prediction') or 0.0),
                    'sum_observed': float(row.get('sum_observed') or 0.0),
                }
        self.updated = int(raw.get('updates') or 0)
        self.last_decay_ts = float(raw.get('last_decay_ts') or 0.0)

    def _factor(self, age):
        return math.exp(-math.log(2) * max(0.0, float(age)) / self.half_life)

    def _decay_row(self, row, ts):
        if ts - row['ts'] < 60:
            return
        factor = self._factor(ts - row['ts'])
        for bins in row['outcomes'].values():
            for i in range(len(bins)):
                bins[i] *= factor
        row['ts'] = ts
        self.last_decay_ts = max(self.last_decay_ts, ts)

    def _record(self, context, destination, delay, ts, weight=1.0):
        weight = max(0.0, float(weight))
        if not context or weight <= 0:
            return
        context = tuple(str(x) for x in context[-2:])
        if context not in self.graph:
            if len(self.graph) >= self.MAX_CONTEXTS:
                del self.graph[min(self.graph, key=lambda key: self.graph[key]['ts'])]
            self.graph[context] = {'ts': float(ts), 'outcomes': {}}
            self.routing_revision += 1
        row = self.graph[context]
        self._decay_row(row, float(ts))
        key = str(destination or '')
        if key not in row['outcomes'] and len(row['outcomes']) >= 15:
            key = ''
        if key not in row['outcomes']:
            self.routing_revision += 1
        elif not any(row['outcomes'][key]):
            self.routing_revision += 1
        bins = row['outcomes'].setdefault(key, [0.0] * 7)
        bins[min(6, max(0, int(math.ceil(max(0.0, float(delay))))))] += weight

    @staticmethod
    def _params(role):
        return ROLE_PARAMS.get(str(role or ''), ROLE_PARAMS['auxiliary'])

    @staticmethod
    def _source_timestamp(source, key, fallback):
        value = source.get(key)
        if value is None:
            value = source.get('ts')
        if value is None:
            value = fallback
        return float(value)

    @classmethod
    def _event_time(cls, source, fallback):
        return cls._source_timestamp(source, 'event_ts', fallback)

    @classmethod
    def _received_time(cls, source, fallback):
        value = source.get('received_ts')
        if value is None:
            value = source.get('event_ts')
        if value is None:
            value = source.get('ts')
        if value is None:
            value = fallback
        return float(value)

    def source_area(self, entity_id):
        row = self.sources.get(entity_id)
        return row.get('area') if isinstance(row, dict) else None

    def source_role(self, entity_id):
        row = self.sources.get(entity_id)
        return row.get('role') if isinstance(row, dict) else None

    def _freshness(self, source, ts):
        event_ts = self._event_time(source, ts)
        received_ts = self._received_time(source, event_ts)
        if (not source.get('available')
                or event_ts > float(ts)
                or received_ts > float(ts)):
            return 0.0
        return self._visible_freshness(source, ts, event_ts, self._params(source.get('role')))

    def _visible_freshness(self, source, ts, event_ts, params):
        if source.get('value') is None:
            return 1.0
        state_since = self._source_timestamp(source, 'state_since_ts', event_ts)
        # A new report from a stateful presence source confirms the continued
        # state. Re-receiving the same HA event advances only received_ts, so a
        # stale poll cannot renew evidence. PIR remains an edge/activity source.
        evidence_ts = (event_ts if source.get('role') in {'radar_occupancy', 'occupancy_binary'}
                       else state_since)
        age = max(0.0, float(ts) - evidence_ts)
        try:
            active = float(source.get('value')) >= .5
        except (TypeError, ValueError):
            active = False
        if not active:
            return 1.0
        stale_after = float(params['stale_after'])
        if age <= stale_after:
            return 1.0
        return math.exp(-math.log(2) * (age - stale_after) /
                        max(1e-6, float(params['half_life'])))

    def _fuse_room(self, area, ts, *, include_evidence=True):
        rows, positive, calibrated, raw_activity, absence = [], [], [], [], []
        observability_terms, direct_active = [], []
        cache = None if include_evidence else getattr(self, "replay_terms", None)
        for eid in sorted(self.area_sources.get(area, ())):
            source = self.sources.get(eid)
            if not source:
                continue
            if cache is not None:
                # Replay replaces sources on new events. Equal-event confirmations
                # mutate receipt and communication. Correct can change trust.
                key = (ts, source.get("received_ts"), source.get("communication_reliability"),
                       source.get("semantic_reliability", 1.0))
                prior = cache.get(eid)
                if prior and prior[0] is source and prior[1] == key:
                    observability_terms.append(prior[2])
                    raw_activity.append(prior[3])
                    continue
            event_ts = self._event_time(source, ts)
            received_ts = self._received_time(source, event_ts)
            if event_ts > float(ts) or received_ts > float(ts):
                continue
            role = str(source.get('role') or 'auxiliary')
            params = self._params(role)
            available = bool(source.get('available'))
            comm = max(0.0, min(1.0, float(source.get('communication_reliability') or 0.0)))
            semantic_reliability = max(
                0.0, min(1.0, float(source.get('semantic_reliability', 1.0) or 0.0))
            )
            evidence_comm = comm * semantic_reliability
            fresh = self._visible_freshness(source, ts, event_ts, params) if available else 0.0
            try:
                q = max(0.0, min(1.0, float(source.get('value')))) if source.get('value') is not None else None
            except (TypeError, ValueError):
                q = None
            observability_terms.append(
                float(params['observability']) * evidence_comm if available else 0.0
            )
            contribution = 0.0
            if available and q is not None:
                if role in {'pir', 'radar_occupancy', 'occupancy_binary', 'tracker'}:
                    if q >= .5:
                        contribution = float(params['active']) * evidence_comm * fresh
                        if contribution > 0:
                            positive.append(contribution)
                            direct_active.append((role, contribution, eid))
                    else:
                        strength = evidence_comm * {
                            'pir': .15, 'radar_occupancy': .95,
                            'occupancy_binary': .75, 'tracker': .70,
                        }.get(role, .25)
                        absence.append(strength)
                        contribution = -strength
                elif role == 'auxiliary_probability':
                    adjusted = .5 + (q - .5) * evidence_comm * fresh
                    calibrated.append(max(0.0, min(1.0, adjusted)))
                    contribution = adjusted - .5
                elif role in {'radar_activity', 'auxiliary'}:
                    contribution = q * float(params['active']) * evidence_comm * fresh
                    raw_activity.append(contribution)
                    if cache is not None:
                        cache[eid] = (source, key, observability_terms[-1], contribution)
            if include_evidence:
                state_since = self._source_timestamp(source, 'state_since_ts', event_ts)
                rows.append({
                    'entity_id': eid,
                    'role': role,
                    'value_semantics': params['semantics'],
                    'available': available,
                    'communication_reliability': comm,
                    'communication_age_seconds': max(0.0, float(ts) - received_ts),
                    'event_age_seconds': max(0.0, float(ts) - event_ts),
                    'semantic_reliability': semantic_reliability,
                    'semantic_reliability_detail': copy.deepcopy(
                        source.get('semantic_reliability_detail')
                    ),
                    'evidence_age_seconds': max(0.0, float(ts) - state_since),
                    'evidence_freshness': fresh,
                    'contribution': contribution,
                })

        remaining = 1.0
        for term in observability_terms:
            remaining *= 1.0 - max(0.0, min(.99, term))
        observability = 1.0 - remaining if observability_terms else 0.0
        if positive:
            rest = 1.0
            for item in positive:
                rest *= 1.0 - max(0.0, min(1.0, item))
            occupancy = 1.0 - rest
        elif calibrated:
            occupancy = sum(calibrated) / len(calibrated)
        elif raw_activity:
            # Activity is only weak likelihood evidence; never a calibrated occupancy p.
            occupancy = min(.45, sum(raw_activity))
        elif absence:
            occupancy = 0.0
        else:
            occupancy = .5  # explicit uninformed distribution, not fabricated empty room

        entropy = 0.0
        if 0.0 < occupancy < 1.0:
            entropy = -(occupancy * math.log2(occupancy) +
                        (1.0 - occupancy) * math.log2(1.0 - occupancy))
        conflict = min(1.0, max(positive) * max(absence)) if positive and absence else 0.0
        if len(calibrated) > 1:
            conflict = max(conflict, min(1.0, max(calibrated) - min(calibrated)))
        return {
            'occupancy': max(0.0, min(1.0, occupancy)),
            'uncertainty': max(0.0, min(1.0, max(entropy, 1.0 - observability, conflict))),
            'observability': max(0.0, min(1.0, observability)),
            'known': bool(observability >= .25),
            'evidence_sources': rows,
            'direct_active': direct_active,
        }

    def _topology_prior(self, path, destination, ts):
        row = self.graph.get(tuple(path[-2:])) or self.graph.get((path[-1],))
        if not row:
            return 1.0
        factor = self._factor(float(ts) - float(row['ts']))
        totals = {dst: sum(bins) * factor for dst, bins in row['outcomes'].items()}
        total = sum(totals.values())
        if total < 2.0:
            return 1.0
        return (totals.get(str(destination), 0.0) + .5) / (total + .5 * max(1, len(totals)))

    def _stationary_anchor(self, area, ts):
        for eid in self.area_sources.get(area, ()):
            source = self.sources.get(eid) or {}
            if source.get('role') != 'radar_occupancy' or not source.get('available'):
                continue
            try:
                active = float(source.get('value')) >= .5
            except (TypeError, ValueError):
                active = False
            if active and self._freshness(source, ts) >= .75:
                return True
        return False

    def _refresh_pending_compat(self):
        if not self.hypotheses:
            self.pending = None
            return
        newest = max(self.hypotheses, key=lambda row: float(row.get('ts') or 0))
        self.pending = ([tuple(newest['path'])], float(newest['ts']))

    def _prune_hypotheses(self, ts):
        alive = [h for h in self.hypotheses
                 if float(h.get('mass') or 0) >= self.MIN_HYPOTHESIS_MASS
                 and 0 <= float(ts) - float(h.get('ts') or 0) <= self.GAP]
        alive.sort(key=lambda row: (-float(row['mass']), -float(row['ts']), tuple(row['path'])))
        self.hypotheses = alive[:self.MAX_HYPOTHESES]
        self._refresh_pending_compat()

    def _movement_enter(self, area, ts, movement_weight=1.0, learn=True,
                        source_id=None, source_device_id=None):
        source_id = str(source_id or '')
        source_device_id = str(source_device_id or '')

        def provenance(hypothesis=None):
            hypothesis = dict(hypothesis or {})
            sources = [str(x) for x in (hypothesis.get('evidence_sources') or []) if x]
            devices = [str(x) for x in (hypothesis.get('evidence_devices') or []) if x]
            if source_id and source_id not in sources:
                sources.append(source_id)
            if source_device_id and source_device_id not in devices:
                devices.append(source_device_id)
            return sorted(sources)[-4:], sorted(devices)[-4:]
        candidates = []
        for hypothesis in self.hypotheses:
            age = float(ts) - float(hypothesis['ts'])
            if age < 0 or age > self.GAP or hypothesis['area'] == area:
                continue
            prior = self._topology_prior(hypothesis['path'], area, ts)
            candidates.append((float(hypothesis['mass']) * max(.05, prior), hypothesis))

        created = []
        if not candidates:
            sources, devices = provenance()
            created.append({
                'path': (area,), 'area': area, 'ts': float(ts), 'mass': 1.0,
                'evidence_sources': sources, 'evidence_devices': devices,
            })
        else:
            candidates.sort(key=lambda item: (-item[0], tuple(item[1]['path'])))
            total_score = sum(score for score, _ in candidates) or 1.0
            if len(candidates) == 1:
                movement_mass = max(.2, min(1.0, movement_weight))
                if self._stationary_anchor(candidates[0][1]['area'], ts):
                    # Strong stationary evidence says the source room may still contain a
                    # person. Keep most mass there instead of inventing an identity move.
                    movement_mass = min(movement_mass, .35)
            else:
                # Several possible anonymous paths: retain a meaningful unexplained branch.
                movement_mass = .70 * max(.2, min(1.0, movement_weight))
            used = 0.0
            for score, hypothesis in candidates:
                assignment = min(float(hypothesis['mass']), movement_mass * score / total_score)
                if assignment <= 0:
                    continue
                if learn:
                    self._record(tuple(hypothesis['path']), area,
                                 max(0.0, float(ts) - float(hypothesis['ts'])), ts, assignment)
                hypothesis['mass'] = max(0.0, float(hypothesis['mass']) - assignment)
                path = tuple((tuple(hypothesis['path']) + (area,))[-2:])
                sources, devices = provenance(hypothesis)
                created.append({
                    'path': path, 'area': area, 'ts': float(ts), 'mass': assignment,
                    'evidence_sources': sources, 'evidence_devices': devices,
                })
                used += assignment
            unexplained = max(0.0, 1.0 - used)
            if unexplained >= self.MIN_HYPOTHESIS_MASS:
                sources, devices = provenance()
                created.append({
                    'path': (area,), 'area': area, 'ts': float(ts), 'mass': unexplained,
                    'evidence_sources': sources, 'evidence_devices': devices,
                })
        self.hypotheses.extend(created)
        self.arrivals.append((area, float(ts)))
        self._prune_hypotheses(ts)

    @staticmethod
    def _boundary_targets(evidence):
        raw = (evidence or {}).get('boundary_for')
        if raw is None:
            return []
        if isinstance(raw, str):
            values = [raw]
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = [raw]
        out = []
        for value in values:
            value = str(value or '').strip()
            if value and value not in out:
                out.append(value)
        return out

    def _record_boundary_hint(self, entity_id, source_area, targets, ts, mass):
        mass = max(0.0, min(.85, float(mass)))
        if mass <= 0:
            return
        for target in targets:
            self.boundary_hints.append({
                'entity_id': str(entity_id),
                'source_area': source_area,
                'target_area': str(target),
                'ts': float(ts),
                'mass': mass,
            })

    def _boundary_forecast(self, area, ts):
        """Short-lived explicit arrival prior; never occupancy_now evidence."""
        probabilities = [0.0, 0.0, 0.0]
        evidence = []
        confidence = 0.0
        for hint in list(self.boundary_hints):
            if str(hint.get('target_area') or '') != str(area or ''):
                continue
            age = float(ts) - float(hint.get('ts') or 0.0)
            if age < 0 or age > self.BOUNDARY_HINT_TTL:
                continue
            freshness = math.exp(
                -math.log(2) * age / max(1e-6, self.BOUNDARY_HINT_HALF_LIFE)
            )
            mass = max(0.0, min(.85, float(hint.get('mass') or 0.0)))
            strength = mass * freshness
            confidence = max(confidence, strength)
            for idx, horizon_gain in enumerate((.40, .68, .82)):
                p = max(0.0, min(.85, strength * horizon_gain))
                probabilities[idx] = 1.0 - (1.0 - probabilities[idx]) * (1.0 - p)
            evidence.append({
                'entity_id': hint.get('entity_id'),
                'source_area': hint.get('source_area'),
                'target_area': hint.get('target_area'),
                'age_seconds': max(0.0, age),
                'strength': strength,
                'semantics': 'explicit_boundary_arrival_precursor',
            })
        return probabilities, confidence, evidence

    def expire(self, ts, learn=True):
        with self.lock:
            # Engine's initial snapshot historically clears arrivals+pending to prevent
            # startup states from becoming fresh movement. Mirror that reset for v2.
            if self.hypotheses and self.pending is None and not self.arrivals:
                self.hypotheses.clear()
            remaining = []
            for hypothesis in self.hypotheses:
                age = float(ts) - float(hypothesis['ts'])
                if age > self.GAP:
                    if learn and float(hypothesis.get('mass') or 0) > 0:
                        self._record(tuple(hypothesis['path']), None, age, ts,
                                     hypothesis['mass'])
                elif age >= 0:
                    remaining.append(hypothesis)
            self.hypotheses = remaining
            self.boundary_hints = deque(
                (
                    hint for hint in self.boundary_hints
                    if 0 <= float(ts) - float(hint.get('ts') or 0.0) <= self.BOUNDARY_HINT_TTL
                ),
                maxlen=16,
            )
            self._prune_hypotheses(ts)

    def reset_movement_state(self):
        with self.lock:
            self.arrivals.clear()
            self.hypotheses.clear()
            self.boundary_hints.clear()
            self.pending = None

    def reset_live_state(self):
        with self.lock:
            self.values = {}
            self.sources = {}
            self.area_sources = {}
            self.reset_movement_state()
            self.last_ts = 0.0

    def observe(self, entity_id, area, probability, ts, learn=True, evidence=None,
                event_ts=None, received_ts=None):
        """Observe one source with separate event and receive clocks.

        The ts argument remains the processing clock for backwards compatibility.
        Movement and transition hypotheses advance on receive/processing time, while
        evidence freshness remains anchored to the HA event/change time.
        """
        if not area:
            return False
        processing_ts = float(received_ts if received_ts is not None else ts)
        event_ts = float(event_ts if event_ts is not None else ts)
        received_ts = float(received_ts if received_ts is not None else processing_ts)
        evidence = dict(evidence or {})
        role = str(evidence.get('role') or
                   ('occupancy_binary' if probability in (0, 1, 0.0, 1.0, None) else 'auxiliary'))
        params = self._params(role)
        with self.lock:
            previous = self.sources.get(entity_id)
            if previous:
                previous_event = self._event_time(previous, event_ts)
                previous_received = self._received_time(previous, previous_event)
                if event_ts < previous_event - 1e-9:
                    return False
                if abs(event_ts - previous_event) <= 1e-9:
                    same_confirmation = bool(
                        previous.get('area') == area
                        and previous.get('available') == (probability is not None)
                        and previous.get('value') == probability
                        and previous.get('role') == role
                    )
                    if not same_confirmation or received_ts <= previous_received + 1e-9:
                        return False
                    self.expire(processing_ts, learn=False)
                    if probability is None:
                        communication = 0.0
                    elif not previous.get('available'):
                        communication = .60
                    else:
                        communication = min(
                            1.0,
                            float(previous.get('communication_reliability') or .6) + .15,
                        )
                    previous['received_ts'] = received_ts
                    previous['communication_reliability'] = communication
                    previous['available'] = probability is not None
                    previous['value_semantics'] = (
                        evidence.get('value_semantics') or params['semantics']
                    )
                    self.last_ts = max(self.last_ts, processing_ts)
                    self.revision += 1
                    return False

            if area not in self.values and len(self.values) >= self.MAX_AREAS:
                return False
            if entity_id not in self.sources and len(self.sources) >= self.MAX_SOURCES:
                return False
            self.expire(processing_ts, learn)
            old_area = previous.get('area') if previous else None
            old_p = float(self.values.get(area, {}).get('p', 0.0))
            available = probability is not None
            if not available:
                communication = 0.0
            elif previous and not previous.get('available'):
                communication = .60
            elif previous:
                communication = min(
                    1.0, float(previous.get('communication_reliability') or .6) + .15
                )
            else:
                communication = 1.0
            same_state = bool(
                previous
                and previous.get('available') == available
                and previous.get('value') == probability
                and previous.get('role') == role
            )
            state_since = (
                self._source_timestamp(previous, 'state_since_ts', event_ts)
                if same_state else event_ts
            )
            try:
                previous_active = bool(
                    previous and previous.get('available')
                    and float(previous.get('value')) >= .5
                )
            except (TypeError, ValueError):
                previous_active = False
            try:
                current_active = bool(available and float(probability) >= .5)
            except (TypeError, ValueError):
                current_active = False
            boundary_targets = self._boundary_targets(evidence)
            self.sources[entity_id] = {
                'area': area,
                'value': probability,
                'ts': event_ts,
                'event_ts': event_ts,
                'received_ts': received_ts,
                'state_since_ts': state_since,
                'available': available,
                'communication_reliability': communication,
                'role': role,
                'device_id': evidence.get('device_id'),
                'value_semantics': evidence.get('value_semantics') or params['semantics'],
                'boundary_for': list(boundary_targets),
            }
            if current_active and not previous_active and boundary_targets:
                movement = float(params.get('movement') or 0.0)
                boundary_mass = max(.25, min(.85, movement if movement > 0 else .35))
                self._record_boundary_hint(
                    entity_id, area, boundary_targets, processing_ts,
                    boundary_mass * communication,
                )
            if old_area and old_area != area:
                self.area_sources.get(old_area, set()).discard(entity_id)
            self.area_sources.setdefault(area, set()).add(entity_id)
            if old_area and old_area != area:
                prior = self._fuse_room(old_area, processing_ts, include_evidence=False)
                old_slot = self.values.setdefault(
                    old_area, {'p': .5, 'arrival': None, 'departure': None}
                )
                old_slot.update(
                    p=prior['occupancy'], known=prior['known'],
                    observability=prior['observability'], uncertainty=prior['uncertainty']
                )
            # Observation updates consume the fused values and direct-active
            # signal. Forecast still returns detached per-source diagnostics.
            belief = self._fuse_room(area, processing_ts, include_evidence=False)
            slot = self.values.setdefault(
                area, {'p': .5, 'arrival': None, 'departure': None}
            )
            slot.update(
                p=belief['occupancy'], known=belief['known'],
                observability=belief['observability'], uncertainty=belief['uncertainty']
            )
            new_p = float(belief['occupancy'])
            entered = bool(belief['direct_active'] and new_p >= .5 and old_p < .5)
            departed = bool(new_p < .5 and old_p >= .5 and available)
            if entered:
                self._movement_enter(
                    area, processing_ts, float(params.get('movement') or 0.0), learn=learn,
                    source_id=entity_id, source_device_id=evidence.get('device_id'),
                )
                slot['arrival'] = processing_ts
            elif departed:
                slot['departure'] = processing_ts
                if learn and slot.get('arrival') is not None:
                    duration = min(
                        600,
                        max(0, int(math.ceil(processing_ts - float(slot['arrival'])))),
                    )
                    row = self.dwell.setdefault(
                        area, {'ts': processing_ts, 'outcomes': {}}
                    )
                    self._decay_row(row, processing_ts)
                    bins = row['outcomes'].setdefault('duration', [0.0] * 61)
                    bins[min(60, duration // 10)] += 1
            self.last_ts = max(self.last_ts, processing_ts)
            self.updated += int(bool(learn))
            self.revision += 1
            self._refresh_pending_compat()
            return entered or departed

    def _active_hypotheses(self, ts):
        if self.hypotheses and self.pending is None and not self.arrivals:
            self.hypotheses.clear()
        active = [copy.deepcopy(h) for h in self.hypotheses
                  if 0 <= float(ts) - float(h['ts']) <= self.GAP and float(h['mass']) > 0]
        if active:
            return active
        # Compatibility for tests/diagnostics that seed an anonymous path manually.
        recent = [(area, stamp) for area, stamp in self.arrivals
                  if 0 <= float(ts) - float(stamp) <= self.GAP]
        if recent:
            path = tuple(area for area, _ in recent[-2:])
            return [{
                'path': path, 'area': path[-1], 'ts': float(recent[-1][1]), 'mass': 1.0,
                'evidence_sources': [], 'evidence_devices': [],
            }]
        return []

    def _arrival_forecast(self, area, ts):
        hypotheses = self._active_hypotheses(ts)
        probabilities, support = [], 0.0
        for horizon in (1, 3, 5):
            hits = trials = 0.0
            for hypothesis in hypotheses:
                path = tuple(hypothesis['path'])
                row = self.graph.get(path) or self.graph.get((path[-1],))
                if not row:
                    continue
                age = max(0.0, float(ts) - float(hypothesis['ts']))
                factor = self._factor(float(ts) - float(row['ts'])) * float(hypothesis['mass'])
                for destination, bins in row['outcomes'].items():
                    for delay, count in enumerate(bins):
                        weighted = float(count) * factor
                        if delay > age or delay == 6:
                            trials += weighted
                        if destination == area and age < delay <= min(5.0, age + horizon):
                            hits += weighted
            support = max(support, trials)
            probabilities.append(hits / (trials + 2.0))
        return probabilities, support, hypotheses

    def trajectory_areas_for(self, area):
        """Routing topology only; probabilities/confidence remain learned features.

        A competing destination can replace an arrival hypothesis, so routing only
        incoming rooms would miss cancellation of an anticipated entry. No unrelated
        room is included simply because it has a presence sensor.
        """
        if not area:
            return set()
        related = set()
        with self.lock:
            for path, row in self.graph.items():
                outcomes = {destination for destination, bins in row['outcomes'].items()
                            if destination and any(float(value) > 0 for value in bins)}
                if area in outcomes or area in path:
                    related.update(path)
                    related.update(outcomes)
        related.discard(area)
        return related

    def _departure_forecast(self, area, ts, occupancy):
        slot, dwell = self.values.get(area, {}), self.dwell.get(area)
        if occupancy < .5 or not dwell or slot.get('arrival') is None:
            return 0.0
        elapsed = max(0.0, float(ts) - float(slot['arrival']))
        bins = dwell['outcomes'].get('duration', [])
        alive = sum(value for idx, value in enumerate(bins) if (idx + 1) * 10 > elapsed)
        soon = sum(value for idx, value in enumerate(bins)
                   if elapsed < (idx + 1) * 10 <= elapsed + 5)
        factor = self._factor(float(ts) - float(dwell['ts']))
        return soon * factor / (alive * factor + 2.0)

    def forecast(self, area, ts, *, include_evidence=True):
        with self.lock:
            ts = float(ts)
            belief = self._fuse_room(area, ts, include_evidence=include_evidence) if area else {
                'occupancy': .5, 'uncertainty': 1.0, 'observability': 0.0,
                'known': False, 'evidence_sources': [], 'direct_active': [],
            }
            now = float(belief['occupancy'])
            learned_arrivals, support, hypotheses = (
                self._arrival_forecast(area, ts) if area else ([0, 0, 0], 0.0, [])
            )
            boundary_arrivals, boundary_confidence, boundary_evidence = (
                self._boundary_forecast(area, ts) if area else ([0, 0, 0], 0.0, [])
            )
            arrivals = [
                1.0 - (1.0 - max(0.0, min(1.0, learned))) *
                      (1.0 - max(0.0, min(1.0, boundary)))
                for learned, boundary in zip(learned_arrivals, boundary_arrivals)
            ]
            departure = self._departure_forecast(area, ts, now) if area else 0.0
            occupancy_h = [
                max(0.0, min(1.0, now * (1.0 - departure * horizon / 5.0) +
                             (1.0 - now) * arrival))
                for horizon, arrival in zip((1, 3, 5), arrivals)
            ]
            trajectory_confidence = support / (support + 8.0)
            arrival_evidence_confidence = max(
                trajectory_confidence, float(boundary_confidence)
            )
            if area:
                slot = self.values.setdefault(area, {'p': now, 'arrival': None, 'departure': None})
                slot.update(p=now, known=belief['known'], observability=belief['observability'],
                            uncertainty=belief['uncertainty'])
            return dict(zip(FEATURE_NAMES,
                            [now] + occupancy_h + [arrivals[-1], departure, trajectory_confidence])) | {
                'area_id': area,
                'known': bool(belief['known']),
                'support': support,
                'uncertainty': belief['uncertainty'],
                'observability': belief['observability'],
                'evidence_sources': belief['evidence_sources'],
                'arrival_probability_by_horizon': {
                    '1s': arrivals[0], '3s': arrivals[1], '5s': arrivals[2],
                },
                'learned_arrival_probability_by_horizon': {
                    '1s': learned_arrivals[0], '3s': learned_arrivals[1], '5s': learned_arrivals[2],
                },
                'boundary_arrival_probability_by_horizon': {
                    '1s': boundary_arrivals[0], '3s': boundary_arrivals[1], '5s': boundary_arrivals[2],
                },
                'boundary_evidence': boundary_evidence,
                'arrival_evidence_confidence': arrival_evidence_confidence,
                'movement_hypotheses': [
                    {
                        'path': list(h['path']), 'mass': float(h['mass']),
                        'age_seconds': max(0.0, ts - float(h['ts'])),
                        'evidence_sources': list(h.get('evidence_sources') or []),
                        'evidence_devices': list(h.get('evidence_devices') or []),
                    }
                    for h in sorted(hypotheses, key=lambda row: -float(row['mass']))[:self.MAX_HYPOTHESES]
                ],
                'arrival_prior_sources': sorted({
                    str(source) for h in hypotheses
                    for source in (h.get('evidence_sources') or []) if source
                }),
                'arrival_prior_devices': sorted({
                    str(device) for h in hypotheses
                    for device in (h.get('evidence_devices') or []) if device
                }),
                'model_version': self.VERSION,
            }

    def record_calibration_label(self, prediction, observed, source):
        """Measure calibration from an independent label without training room state."""
        source = str(source or '').strip()
        if not source or source.startswith('model:'):
            raise ValueError('Calibration requires an independent label source')
        p = float(prediction)
        if not math.isfinite(p) or not 0 <= p <= 1:
            raise ValueError('Calibration prediction must be within [0,1]')
        y = 1.0 if bool(observed) else 0.0
        with self.lock:
            row = self.calibration['bins'][min(4, int(p * 5))]
            row['count'] += 1
            row['sum_prediction'] += p
            row['sum_observed'] += y
            self.calibration['count'] += 1
            self.calibration['sum_brier'] += (p - y) ** 2
            return self.calibration_metrics()

    def calibration_metrics(self):
        with self.lock:
            count = int(self.calibration.get('count') or 0)
            bins = []
            for idx, row in enumerate(self.calibration.get('bins') or []):
                n = int(row.get('count') or 0)
                bins.append({
                    'lo': idx / 5.0,
                    'hi': (idx + 1) / 5.0,
                    'count': n,
                    'mean_prediction': row['sum_prediction'] / n if n else None,
                    'observed_frequency': row['sum_observed'] / n if n else None,
                })
            return {
                'independent_labels': count,
                'brier_score': float(self.calibration.get('sum_brier') or 0.0) / count if count else None,
                'bins': bins,
            }

    def export(self):
        with self.lock:
            return {
                'version': self.VERSION,
                'time_contract_version': self.TIME_CONTRACT_VERSION,
                'model': 'RoomBeliefModel',
                'updates': self.updated,
                'last_decay_ts': self.last_decay_ts,
                'graph': [
                    {'context': list(key), 'ts': row['ts'],
                     'outcomes': {dst: list(bins) for dst, bins in row['outcomes'].items()}}
                    for key, row in self.graph.items()
                ],
                'dwell': {
                    area: {'ts': row['ts'],
                           'outcomes': {dst: list(bins) for dst, bins in row['outcomes'].items()}}
                    for area, row in self.dwell.items()
                },
                'calibration': copy.deepcopy(self.calibration),
            }

    def live_delta(self, cutoff):
        with self.lock:
            delta = RoomBeliefModel(self.half_life / 86400)
            delta.values = copy.deepcopy(self.values)
            delta.sources = copy.deepcopy(self.sources)
            delta.area_sources = {area: set(ids) for area, ids in self.area_sources.items()}
            delta.arrivals = deque(self.arrivals, maxlen=8)
            delta.hypotheses = copy.deepcopy(self.hypotheses)
            delta.boundary_hints = deque(copy.deepcopy(list(self.boundary_hints)), maxlen=16)
            delta.last_ts = self.last_ts
            delta._refresh_pending_compat()
            delta.expire(cutoff, learn=False)
            return delta

    def merge_statistics(self, delta):
        with self.lock, delta.lock:
            for target, incoming, limit in (
                (self.graph, delta.graph, self.MAX_CONTEXTS),
                (self.dwell, delta.dwell, self.MAX_AREAS),
            ):
                for key, source in incoming.items():
                    if key not in target:
                        if len(target) >= limit:
                            del target[min(target, key=lambda item: target[item]['ts'])]
                        target[key] = copy.deepcopy(source)
                        continue
                    row = target[key]
                    ts = max(float(row['ts']), float(source['ts']))
                    left = self._factor(ts - float(row['ts']))
                    right = self._factor(ts - float(source['ts']))
                    for bins in row['outcomes'].values():
                        for idx in range(len(bins)):
                            bins[idx] *= left
                    for destination, bins in source['outcomes'].items():
                        destination = str(destination)
                        if destination not in row['outcomes'] and len(row['outcomes']) >= 15:
                            destination = ''
                        merged = row['outcomes'].setdefault(destination, [0.0] * len(bins))
                        for idx, value in enumerate(bins):
                            merged[idx] += float(value) * right
                    row['ts'] = ts
            for idx in range(5):
                left, right = self.calibration['bins'][idx], delta.calibration['bins'][idx]
                left['count'] += int(right.get('count') or 0)
                left['sum_prediction'] += float(right.get('sum_prediction') or 0.0)
                left['sum_observed'] += float(right.get('sum_observed') or 0.0)
            self.calibration['count'] += int(delta.calibration.get('count') or 0)
            self.calibration['sum_brier'] += float(delta.calibration.get('sum_brier') or 0.0)
            self.updated += delta.updated
            self.routing_revision += 1
            self.last_decay_ts = max(self.last_decay_ts, delta.last_decay_ts)

    def diagnostics(self, ts):
        with self.lock:
            transitions, topology = [], {}
            for key, row in self.graph.items():
                total = sum(sum(bins) for bins in row['outcomes'].values())
                factor = self._factor(float(ts) - float(row['ts']))
                for destination, bins in row['outcomes'].items():
                    if not destination:
                        continue
                    weight = sum(bins) * factor
                    transitions.append({
                        'path': list(key) + [destination],
                        'probability': weight / (total * factor + 2.0),
                        'weight': weight,
                    })
                    topology[(key[-1], destination)] = topology.get((key[-1], destination), 0.0) + weight
            active_rooms = []
            for area in sorted(self.values):
                row = self.forecast(area, ts)
                if row['occupancy_now'] >= .5:
                    active_rooms.append({
                        'area_id': area,
                        'occupancy_now': row['occupancy_now'],
                        'uncertainty': row['uncertainty'],
                    })
            return {
                'model': 'RoomBeliefModel',
                'version': self.VERSION,
                'migrated_from': self.migrated_from,
                'time_contract_version': self.TIME_CONTRACT_VERSION,
                'time_contract_loaded': self.time_contract_loaded,
                'areas': len(self.values),
                'edges': len(transitions),
                'updates': self.updated,
                'revision': self.revision,
                'half_life_days': self.half_life / 86400,
                'active_rooms': active_rooms,
                'anonymous_movement_hypotheses': len(self.hypotheses),
                'active_boundary_hints': len(self.boundary_hints),
                'top_transitions': sorted(transitions, key=lambda row: row['weight'], reverse=True)[:10],
                'topology_edges': [
                    {'from': origin, 'to': destination, 'weight': weight}
                    for (origin, destination), weight in
                    sorted(topology.items(), key=lambda item: -item[1])[:20]
                ],
                'calibration': self.calibration_metrics(),
            }


# Historical import compatibility without a second implementation.
SharedHomeStateModel = RoomBeliefModel
