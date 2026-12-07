#!/usr/bin/env python3

import json
import math
import os

import time
from functools import lru_cache

from datetime import datetime, timezone

from pathlib import Path

try:
    from websockets.sync.client import connect as ws_connect
except Exception:
    ws_connect = None

APP_VERSION = "0.16.0"
HISTORY_BOOTSTRAP_REVISION = "target-attrs-v2"
TRAINING_REVISION = "shared-home-intents-v26"
DATA_DIR = Path(os.environ.get("ADAPTIVE_AI_DATA", "/data"))
DB_PATH = DATA_DIR / "adaptive_ai.db"
OPTIONS_PATH = DATA_DIR / "options.json"
STATIC_DIR = Path(__file__).parent / "static"

HA_BASE_URL = os.environ.get("HA_BASE_URL", "http://supervisor/core/api").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")

DEFAULT_OPTIONS = {
    "max_recovery_attempts": 4096,
    "max_recovery_depth": 32,
    "max_recovery_wall_seconds": 120,
    "max_recovery_memory_mb": 8,
    "max_recovery_disk_mb": 512,
    "training_pattern_weighting_enabled": True,
    "training_pattern_min_days": 3,
    "training_light_outcome_enabled": True,
    "historical_light_ambiguous_override_seconds": 90,
    "policy_half_life_days": 30,
    "home_model_half_life_days": 45,
    "entity_area_mapping": "{}",
    "intent_ttl_seconds": 2,
    "poll_seconds": 30,
    # With a healthy state_changed websocket, /states is only a consistency resync.
    # Avoid rebuilding 700+ entity context every 30 s on Raspberry Pi.
    "realtime_resync_seconds": 900,
    # If realtime is unavailable, keep Current usable without restoring the old 30 s lag.
    # Delta-only reconciliation makes this temporary fallback cheap enough for Pi 4.
    "realtime_fallback_poll_seconds": 2,
    "proactive_tick_seconds": 1,
    # Cold startup prediction warm-up fills only free inference-worker slots and never
    # waits for Home Assistant to become completely quiet.
    "startup_warmup_targets_per_tick": 2,
    # The 1 s engine tick is a lightweight deadline scheduler, not a global inference loop.
    "fast_idle_inference_interval_seconds": 30,
    "idle_inference_interval_seconds": 30,
    "realtime_inference_debounce_ms": 0,
    "prediction_lead_seconds": 1,  # reactive default: act ~1s before the historical/manual action
    "prediction_horizons_seconds": "1",
    "correction_window_seconds": 90,
    "reward_window_seconds": 90,
    "feature_dimensions": 128,
    # U04b shared neural observer: opt-in diagnostic, never authorizes actions.
    "universal_observer_enabled": False,
    # U04c: independent action observer; requires U04b observer opt-in.
    "universal_action_observer_enabled": False,
    "universal_training_collector_enabled": False,
    "max_context_entities": 28,
    "temporal_short_seconds": 60,
    "temporal_long_seconds": 300,
    "fast_temporal_short_seconds": 2,
    "fast_temporal_long_seconds": 12,
    "fast_recent_change_seconds": 3,
    "fast_series_lags_seconds": "1,3,10",
    "fast_max_context_entities": 8,
    "context_challenger_count": 4,
    "context_row_flush_seconds": 30,
    "context_row_ram_mb": 64,
    "context_tournament_enabled": True,
    "context_tournament_min_samples": 40,
    "context_tournament_min_days": 3,
    "context_tournament_min_gain": 0.03,
    "context_primary_replacement_gain": 0.07,
    "context_tournament_consecutive_wins": 3,
    "context_tournament_evaluation_hours": 24,
    "context_tournament_cooldown_hours": 24,
    "context_schema_probation_samples": 50,
    "fast_clock_context_weight": 0.15,
    "fast_causal_driver_min_score": 0.50,
    "fast_causal_driver_reserve": 2,
    "fast_precursor_on_seconds": 8,
    "fast_precursor_off_seconds": 120,
    "fast_upstream_lead_seconds": 4,
    "primary_local_sensor_reserve": 4,
    "automation_context_reserve": 8,
    "candidate_benchmark_threshold": 0.78,
    "candidate_benchmark_min_samples": 12,
    "agent_training_chunk_hours": 6,
    # Stage 8 keeps the overlap as a logical equivalence window, but skips rescanning
    # it after reconstructing the minimal open-dwell state at each chunk boundary.
    "agent_training_overlap_hours": 6,
    "agent_training_stateful_continuation": True,
    "agent_training_history_days": 7,
    # Raw replay and any optional sparse replay share the same storage horizon.
    "agent_training_long_memory_days": 7,
    "agent_training_long_memory_max_samples": 96,
    "agent_training_long_memory_max_mass_ratio": 0.50,
    "agent_training_pause_ms": 0,
    "min_historical_support": 0.20,
    "max_context_novelty": 0.85,
    "confidence_validation_fraction": 0.20,
    "confidence_min_validation_samples": 12,
    # vNext Stage 4: frozen future-holdout is reported beside the established
    # prequential score. Keep the new qualification gate audit-only until real-home
    # sample coverage has been observed; enabling it requires both gates to pass.
    "candidate_frozen_holdout_gate_enabled": False,
    "block_control_on_automation_conflict": True,
    "action_bins": 31,
    "rl_alpha": 0.65,
    "policy_backend_shadow_enabled": False,
    "policy_backend_shadow_max_features": 24,
    "policy_backend_shadow_ridge": 1.0,
    "history_bootstrap_days": 14,
    "archive_retention_days": 14,
    "storage_budget_mode": "auto",
    "storage_auto_use_percent": 50,
    "storage_diagnostic_retention_hours": 24,
    "storage_pressure_retention_hours": 1,
    "storage_database_max_mb": 2048,
    "storage_wal_max_mb": 128,
    "storage_wal_quiesce_ms": 100,
    "runtime_sqlite_cache_mb": 256,
    "runtime_episode_comparison_cache_mb": 64,
    "runtime_candidate_evidence_mb": 16,
    "runtime_thread_switch_ms": 1,
    "runtime_compute_ram_mb": 256,
    "runtime_tournament_ram_mb": 256,
    "runtime_shadow_observation_interval_ms": 1000,
    "runtime_shadow_max_deferral_ms": 5000,
    "storage_min_free_mb": 2048,
    "archive_context_interval_seconds": 30,
    "auto_agent_min_changes": 2,
    "auto_agent_recent_days": 14,
    "max_auto_agents": 250,
    "automation_scan_enabled": True,
    "automation_hint_weight": 0.85,
    "history_maintenance_minutes": 30,
    "history_fast_context_hours": 24,
    "history_fast_target_hours": 6,
    "history_parallel_requests": 1,
    "history_context_import_interval_seconds": 60,
    "history_background_pause_ms": 1500,
    "history_background_start_delay_seconds": 60,
    "background_cpu_duty_cycle": 0.20,
    "process_nice": 10,
    "training_cpu_duty_cycle": 0.85,
    "training_archive_batch_rows": 64,
    "training_experience_batch_rows": 256,
    "training_replay_ram_cache_rows": 65536,
    "training_replay_ram_cache_entry_rows": 2048,
    "training_ram_replay_index_mb": 192,
    "training_transition_edge_max_rows_per_entity": 65536,
    "training_feature_snapshot_cache_entries": 512,
    "training_feature_snapshot_cache_units": 65536,
    # RAM-first historical replay. These are upper bounds; the isolated worker derives
    # a smaller effective profile from MemTotal/MemAvailable before each heavy job.
    "training_home_context_cache_entries": 64,
    "training_home_context_cache_units": 32768,
    "training_sqlite_cache_mb": 128,
    "training_preparation_memory_limit_mb": 1536,
    "training_recorder_batch_rows": 1024,
    "training_recorder_capacity_wait_seconds": 300,
    # Stage-2 semantic observation contract. Active Ridge inference still uses the
    # existing ExplicitFeatureSchema in 0.14.81; these bounds prepare future backends.
    "observation_selected_features": 96,
    "observation_freshness_tau_seconds": 300,
    # Stage-3 neural policy is inference/persistence only and hard-gated to Shadow.
    # Hidden sizes remain deliberately tiny for Raspberry Pi class hosts.
    "tiny_mlp_shadow_enabled": True,
    # Hybrid authority: Tiny MLP may select an action only when Ridge independently
    # supports that exact arm. Ridge still owns confidence, support, novelty, horizon,
    # ActionIntent freshness and Executor safety checks; every failure falls back to Ridge.
    "hybrid_policy_enabled": True,
    "hybrid_policy_min_ridge_confidence": 0.60,
    "hybrid_policy_min_ridge_support": 0.20,
    "hybrid_policy_max_ridge_novelty": 0.85,
    "hybrid_policy_min_mlp_decision_strength": 0.55,
    "tiny_mlp_hidden_layers": "32,16",
    "tiny_mlp_init_seed": 1482,
    "tiny_mlp_supervised_training_enabled": True,
    "tiny_mlp_train_min_samples": 24,
    "tiny_mlp_train_max_samples": 4096,
    "tiny_mlp_holdout_max_samples": 4096,
    "tiny_mlp_train_max_epochs": 12,
    "tiny_mlp_train_batch_size": 16,
    "tiny_mlp_learning_rate": 0.012,
    "tiny_mlp_l2": 0.0001,
    "tiny_mlp_gradient_clip": 1.0,
    "tiny_mlp_early_stop_patience": 3,
    "tiny_mlp_early_stop_min_delta": 0.001,
    # Agent Training vNext Stage 6: a neural challenger must improve balanced/overall
    # frozen-holdout accuracy by a practical margin and win an exact paired correctness
    # test on the identical rows. Small numerical wins no longer replace Ridge.
    "tiny_mlp_tournament_min_gain": 0.03,
    "tiny_mlp_tournament_significance_alpha": 0.05,
    # Eight discordant rows is the smallest n where a 7:1 paired advantage can
    # pass alpha=.05 (9/256 ~= .035), avoiding promotion on a handful of perfect wins.
    "tiny_mlp_tournament_min_discordant_pairs": 8,
    "tiny_mlp_max_parameters": 50000,
    "tiny_mlp_max_serialized_bytes": 524288,
    # Stage-5 Manual Correct: incremental neural fine-tune. Explicit labels remain
    # supervised data and are mixed with bounded replay; reward learning stays disabled.
    "tiny_mlp_correct_fraction": 0.25,
    "tiny_mlp_correct_max_samples": 256,
    "tiny_mlp_correct_replay_samples": 192,
    "tiny_mlp_correct_holdout_samples": 64,
    "tiny_mlp_correct_holdout_exclusion_seconds": 90,
    "tiny_mlp_correct_nearby_seconds": "10,30",
    "tiny_mlp_correct_max_epochs": 6,
    "tiny_mlp_correct_batch_size": 16,
    "tiny_mlp_correct_learning_rate": 0.003,
    "tiny_mlp_correct_l2": 0.0001,
    "tiny_mlp_correct_gradient_clip": 0.5,
    "tiny_mlp_correct_early_stop_patience": 2,
    "tiny_mlp_correct_early_stop_min_delta": 0.0005,
    "tiny_mlp_correct_min_holdout_samples": 12,
    "tiny_mlp_correct_max_accuracy_regression": 0.03,
    "tiny_mlp_correct_min_parent_agreement": 0.85,
    "tiny_mlp_correct_min_nearby_agreement": 0.75,
    "tiny_mlp_correct_max_regression_fraction": 0.10,
    "tiny_mlp_correct_max_parent_relative_l2": 0.20,
    "tiny_mlp_correct_min_correction_fit": 0.95,
    # Stage-6 Automatic Correct: collect/audit trusted outcome rewards only.
    # These values gate what may enter the future Offline-RL buffer; Stage 6 itself
    # performs no policy update from reward experiences.
    "automatic_correct_min_confidence": 0.80,
    "automatic_correct_min_source_reliability": 0.80,
    # Observer-only false-activation context window. Kept intentionally much shorter
    # than the 90 s reward window so unrelated later household motion is not attributed
    # to the original fast-light activation.
    "false_activation_observer_seconds": 12.0,
    # Stage-7 conservative Offline RL. Trusted Stage-6 rows are the only reward input.
    "offline_rl_min_trusted_samples": 24,
    "offline_rl_max_trusted_samples": 512,
    "offline_rl_holdout_fraction": 0.25,
    "offline_rl_min_holdout_samples": 8,
    "offline_rl_max_train_samples": 384,
    "offline_rl_min_supported_actions": 2,
    "offline_rl_min_action_support": 4,
    "offline_rl_max_epochs": 6,
    "offline_rl_batch_size": 16,
    "offline_rl_learning_rate": 0.0015,
    "offline_rl_reward_clip": 1.0,
    "offline_rl_advantage_clip": 1.5,
    "offline_rl_kl_beta": 2.0,
    "offline_rl_parent_l2": 0.002,
    "offline_rl_manual_weight": 4.0,
    "offline_rl_gradient_clip": 0.5,
    "offline_rl_max_parent_relative_l2": 0.08,
    "offline_rl_early_stop_patience": 2,
    "offline_rl_early_stop_min_delta": 0.0001,
    "offline_rl_min_effective_sample_size": 4.0,
    "offline_rl_min_reward_gain": 0.0,
    "offline_rl_min_parent_agreement": 0.80,
    "offline_rl_max_mean_tv": 0.10,
    "offline_rl_max_max_tv": 0.25,
    "offline_rl_max_unsupported_probability_lift": 0.02,
    "offline_rl_max_regression_fraction": 0.10,
    "offline_rl_max_unseen_context_rate": 0.75,
    "offline_rl_context_distance_threshold": 1.5,
    "offline_rl_worker_timeout_seconds": 120.0,
    # CPU-heavy historical replay runs in one child process. The parent remains the
    # authority for HA ingress/HTTP/queue/control and supervises RSS/CPU/I/O.
    "training_process_isolation": True,
    # 0.14.108: keep one isolated process alive for all logical chunks of one agent.
    # Checkpoints/validation boundaries remain unchanged; only process/cache lifetime grows.
    "training_persistent_worker_enabled": True,
    "training_persistent_worker_cache_enabled": True,
    "training_worker_nice": 10,
    "training_worker_memory_limit_mb": 1536,
    # 0.14.109: two agent replay workers may run on >=4-core hosts with enough RAM.
    # Each worker gets a lower cap so realtime HA keeps explicit headroom.
    "training_parallel_agent_workers": 2,
    "training_parallel_min_available_mb": 2048,
    "training_parallel_worker_memory_limit_mb": 1536,
    "training_worker_memory_floor_mb": 256,
    "training_worker_memory_total_fraction": 0.30,
    "training_worker_memory_available_fraction": 0.50,
    "training_worker_memory_reserve_mb": 512,
    "training_worker_memory_unknown_fallback_mb": 520,
    "training_worker_poll_ms": 200,
    "training_worker_terminate_grace_seconds": 2.0,
    "training_throttle_max_sleep_seconds": 0.50,
    "training_max_continuous_work_ms": 35,
    "training_realtime_event_priority_seconds": 0.30,
    "training_realtime_inference_priority_seconds": 0.40,
    "training_realtime_max_burst_seconds": 0.45,
    "training_realtime_cooldown_seconds": 0.20,
    "training_recorder_refresh_overlap_minutes": 30,
    "manual_agent_training": True,
    "max_concurrent_training_jobs": 1,
    "manual_discovery_hours": 24,
    "teach_rl_feature_min_labels": 12,
    "teach_rl_feature_min_per_binary_class": 5,
    "teach_rl_feature_min_observation_days": 2,
    "teach_rl_feature_score": 0.60,
    "teach_rl_feature_evidence_samples": 24,
    "teach_rl_positive_weight": 6,
    "teach_rl_negative_weight": 3,
    "agent_candidate_future_samples": 40,
    "agent_candidate_future_samples_per_binary_action": 20,
    "agent_candidate_max_accuracy_regression": 0.03,
    "agent_candidate_backup_hours": 24,
}

SUPPORTED_TARGETS = {
    "light": [
        {"property": "power", "label": "Power", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
        {"property": "brightness_pct", "label": "Brightness (%)", "min": 0, "max": 100, "deadband": 3, "exploration_step": 5},
    ],
    "switch": [
        {"property": "power", "label": "Power", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
    ],
    "input_boolean": [
        {"property": "power", "label": "Power", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
    ],
    "climate": [
        {"property": "temperature", "label": "Target temperature", "min": 5, "max": 35, "deadband": 0.3, "exploration_step": 0.2},
    ],
    "cover": [
        {"property": "position", "label": "Position (%)", "min": 0, "max": 100, "deadband": 3, "exploration_step": 5},
    ],
    "fan": [
        {"property": "power", "label": "Power", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
        {"property": "percentage", "label": "Speed (%)", "min": 0, "max": 100, "deadband": 5, "exploration_step": 5},
    ],
    "number": [
        {"property": "value", "label": "Value", "min": 0, "max": 100, "deadband": 0.1, "exploration_step": 5},
    ],
    "input_number": [
        {"property": "value", "label": "Value", "min": 0, "max": 100, "deadband": 0.1, "exploration_step": 5},
    ],
    "media_player": [
        {"property": "power", "label": "Power", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
        {"property": "volume_pct", "label": "Volume (%)", "min": 0, "max": 100, "deadband": 3, "exploration_step": 3},
    ],
    "humidifier": [
        {"property": "humidity", "label": "Target humidity (%)", "min": 30, "max": 80, "deadband": 2, "exploration_step": 2},
    ],
    "water_heater": [
        {"property": "temperature", "label": "Target temperature", "min": 30, "max": 80, "deadband": 0.5, "exploration_step": 0.5},
    ],
    "select": [
        {"property": "option_index", "label": "Selected option", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
    ],
    "input_select": [
        {"property": "option_index", "label": "Selected option", "min": 0, "max": 1, "deadband": 0.5, "exploration_step": 1},
    ],
}

# Domain -> sensor capabilities that usually reduce policy uncertainty.
SENSOR_NEEDS = {
    "light": [
        ("illuminance", "Illuminance", "Lets the agent distinguish dark rooms from daylight without guessing from time."),
        ("occupancy", "Occupancy / presence", "Prevents learning lighting preferences when nobody is using the room."),
        ("activity", "Radar / activity score", "Lets fast lighting follow ESPHome radar scores and AI activity detectors when those signals historically drive the lamp."),
        ("sun", "Sun position", "Adds sunrise, sunset and solar elevation context."),
    ],
    "switch": [
        ("occupancy", "Occupancy / presence", "Helps separate intentional use from background device state."),
        ("activity", "Radar / activity score", "Allows short-series activity scores to reproduce fast occupancy-driven switching."),
    ],
    "input_boolean": [
        ("occupancy", "Occupancy / presence", "Helps connect mode choices with whether people are actually present."),
    ],
    "climate": [
        ("temperature", "Indoor temperature", "Required to understand the thermal state instead of learning only setpoints."),
        ("outdoor_temperature", "Outdoor temperature", "Explains changing heating/cooling demand."),
        ("occupancy", "Occupancy / presence", "Lets comfort policy differ between occupied and empty periods."),
        ("humidity", "Humidity", "Adds comfort and latent-load context."),
        ("window", "Window / door contact", "Avoids learning from periods with open windows or doors."),
    ],
    "cover": [
        ("illuminance", "Illuminance", "Helps connect blind position with glare and daylight."),
        ("sun", "Sun position", "Solar elevation/azimuth is highly informative for shades."),
        ("temperature", "Indoor temperature", "Helps learn solar-gain trade-offs."),
        ("occupancy", "Occupancy / presence", "Prevents optimizing an unused room as if it were occupied."),
        ("window", "Window contact", "Useful for safety and context when the opening is in use."),
    ],
    "fan": [
        ("co2", "CO₂", "A strong demand signal for ventilation."),
        ("humidity", "Humidity", "Important for bathrooms and moisture-driven ventilation."),
        ("occupancy", "Occupancy / presence", "Separates occupied air-quality demand from background ventilation."),
        ("temperature", "Temperature", "Adds thermal-comfort context."),
        ("voc", "VOC / air quality", "Improves ventilation decisions when CO₂ is not the only pollutant."),
    ],
    "media_player": [
        ("occupancy", "Occupancy / presence", "Helps avoid learning media preferences when the room is empty."),
        ("ambient_noise", "Ambient noise", "Can explain preferred listening volume."),
    ],
    "humidifier": [
        ("humidity", "Humidity", "Provides the actual room humidity that should drive the target."),
        ("occupancy", "Occupancy / presence", "Separates comfort preferences from empty-room operation."),
    ],
    "water_heater": [
        ("temperature", "Water temperature", "Provides the thermal state rather than only the target."),
    ],
    "select": [],
    "input_select": [],
}

NUMERIC_ATTRS = {
    "brightness", "current_temperature", "temperature", "humidity", "current_position",
    "percentage", "volume_level", "battery_level", "power", "energy", "pressure",
    "illuminance", "co2", "pm25", "pm10", "volatile_organic_compounds", "signal_strength",
}

def now_ts():
    from tournament_observation_clock import time as observation_time
    return observation_time.time()

def iso_now():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def parse_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("Z", "+00:00")
    # HA emits timezone-aware immutable timestamps, repeatedly read for current,
    # lag, edge and lighting features. Naive strings retain local-TZ semantics.
    if len(text) <= 96 and (text.endswith('+00:00') or '+' in text[10:] or '-' in text[10:]):
        parsed = _parse_aware_ts(text)
        return parsed.timestamp() if isinstance(parsed, datetime) else parsed
    try:
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return None


@lru_cache(maxsize=32768)
def _parse_aware_ts(text):
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is None else parsed.timestamp()
    except Exception:
        return None

def iso_from_ts(ts):
    return datetime.fromtimestamp(float(ts), timezone.utc).astimezone().isoformat(timespec="seconds")

def clamp(v, lo, hi):
    return max(lo, min(hi, v))

def sigmoid(x):
    if x >= 0:
        z = math.exp(-min(x, 60))
        return 1 / (1 + z)
    z = math.exp(max(x, -60))
    return z / (1 + z)

def load_options():
    options = dict(DEFAULT_OPTIONS)
    try:
        if OPTIONS_PATH.exists():
            data = json.loads(OPTIONS_PATH.read_text())
            for key in options:
                if key in data:
                    options[key] = data[key]
            # 0.14.229: use bounded RAM to absorb optional observer writes.
            # Runtime clamps these ceilings to host/cgroup headroom.
            if data.get('context_row_ram_mb') == 16:
                options['context_row_ram_mb'] = 64
            if data.get('runtime_tournament_ram_mb') == 64:
                options['runtime_tournament_ram_mb'] = 256
            # v0.4 migrations: preserve explicit custom values, but move the old shipped
            # defaults to the new event-driven/discovery defaults on upgrade.
            if data.get("poll_seconds") == 2:
                options["poll_seconds"] = 30
            if data.get("auto_agent_min_changes") == 4:
                options["auto_agent_min_changes"] = 2
            if data.get("auto_agent_recent_days") == 7:
                options["auto_agent_recent_days"] = 14
            if data.get("feature_dimensions") == 192:
                options["feature_dimensions"] = 128
            # 0.14.205: ship immediate first-event admission. Busy-target sets
            # still coalesce bursts; preserve other explicitly configured delays.
            if data.get("realtime_inference_debounce_ms") in (25, 75):
                options["realtime_inference_debounce_ms"] = 0
            if data.get("realtime_fallback_poll_seconds") == 10:
                options["realtime_fallback_poll_seconds"] = 2
            # 0.14.15: migrate only the previously shipped defaults. Explicit custom
            # values remain untouched; the new defaults make long historical replay
            # suitable for Raspberry Pi class hosts.
            if data.get("agent_training_chunk_hours") == 24:
                options["agent_training_chunk_hours"] = 6
            if data.get("history_background_pause_ms") == 500:
                options["history_background_pause_ms"] = 1500
            # 0.14.16: the old 10 s startup delay still overlapped first Ingress and
            # HA realtime requests on Raspberry Pi. Preserve explicit custom values.
            if data.get("history_background_start_delay_seconds") == 10:
                options["history_background_start_delay_seconds"] = 60
            # Migrate only defaults shipped by earlier releases. Explicit custom
            # budgets stay untouched; 0.14.96 intentionally raises the former 65%
            # training default while preserving the 35 ms realtime-friendly slice.
            if data.get("training_cpu_duty_cycle") in (0.20, 0.25, 0.55, 0.65):
                options["training_cpu_duty_cycle"] = 0.85
            if data.get("training_max_continuous_work_ms") in (75, 50):
                options["training_max_continuous_work_ms"] = 35
            if data.get("training_throttle_max_sleep_seconds") == 2.0:
                options["training_throttle_max_sleep_seconds"] = 0.50
            if data.get("training_experience_batch_rows") in (64, 128):
                options["training_experience_batch_rows"] = 256
            if data.get("training_replay_ram_cache_rows") in (8192, 16384):
                options["training_replay_ram_cache_rows"] = 65536
            if data.get("training_replay_ram_cache_entry_rows") == 1024:
                options["training_replay_ram_cache_entry_rows"] = 2048
            if data.get("training_home_context_cache_entries") == 32:
                options["training_home_context_cache_entries"] = 64
            if data.get("training_home_context_cache_units") == 8192:
                options["training_home_context_cache_units"] = 32768
            if data.get("training_worker_memory_limit_mb") in (520, 1024):
                options["training_worker_memory_limit_mb"] = 1536
            if data.get("training_parallel_worker_memory_limit_mb") == 768:
                options["training_parallel_worker_memory_limit_mb"] = 1536
            if data.get("training_sqlite_cache_mb") == 64:
                options["training_sqlite_cache_mb"] = 128
    except Exception as exc:
        print(f"[options] Failed to read options: {exc}", flush=True)
    # 0.9 never starts heavy replay implicitly, including installations with the
    # legacy automatic option. One shared job covers agent AND global bootstrap.
    options["manual_agent_training"] = True
    # The training window is capped independently of archival retention.
    # HA may keep the previous 14-day values in its persisted options.json.
    for key in ('agent_training_history_days', 'agent_training_long_memory_days'):
        options[key] = max(1, min(7, float(options.get(key, 7))))
    for key in ('archive_retention_days', 'history_bootstrap_days', 'auto_agent_recent_days'):
        # Upgrade the former persisted default; retain shorter custom windows.
        value = float(options.get(key, 14))
        options[key] = 14 if value == 10 else max(1, min(14, value))
    options["max_concurrent_training_jobs"] = 1
    return options

OPTIONS = load_options()
