"""DataUpdateCoordinator for EV Optimizer."""

from __future__ import annotations

import datetime as _dt
import logging
import math
from datetime import timedelta, datetime, time, timezone

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.helpers.storage import Store
from homeassistant.const import (
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    SERVICE_TURN_ON,
    SERVICE_TURN_OFF,
)

from .const import (
    DOMAIN,
    CONF_CAR_SOC_SENSOR,
    CONF_CAR_PLUGGED_SENSOR,
    CONF_CAR_CAPACITY,
    CONF_CAR_CHARGING_LEVEL_ENTITY,
    CONF_CAR_LIMIT_SERVICE,
    CONF_CAR_ENTITY_ID,
    CONF_CAR_REFRESH_ACTION,
    CONF_CAR_REFRESH_INTERVAL,
    CONF_PRICE_SENSOR,
    CONF_P1_L1,
    CONF_P1_L2,
    CONF_P1_L3,
    CONF_MAX_FUSE,
    CONF_CHARGER_LOSS,
    CONF_CURRENCY,
    CONF_CALENDAR_ENTITY,
    CONF_ZAPTEC_LIMITER,
    CONF_ZAPTEC_RESUME,
    CONF_ZAPTEC_STOP,
    CONF_ZAPTEC_SWITCH,
    CONF_CHARGER_CURRENT_L1,
    CONF_CHARGER_CURRENT_L2,
    CONF_CHARGER_CURRENT_L3,
    CONF_CHARGER_POWER_SENSOR,
    CONF_CHARGER_ENERGY_SENSOR,
    CONF_CHARGER_STATUS_SENSOR,
    CONF_IDLE_REQUEST_ASSIST,
    CONF_IDLE_ASSIST_MAX_MINUTES,
    CHARGER_REQUEST_STATES,
    CHARGER_ACTIVE_STATES,
    DEFAULT_IDLE_REQUEST_ASSIST,
    DEFAULT_IDLE_ASSIST_MAX_MINUTES,
    IDLE_ASSIST_SOC_OVERSHOOT,
    STALE_CHARGER_READING_GRACE_SECONDS,
    SAFETY_CUTOFF_CONFIRM_SECONDS,
    SAFETY_CUTOFF_HOLD_SECONDS,
    MIN_CHARGE_AMPS,
    CONF_CONTIGUOUS_CHARGING,
    CONF_PREFER_LATE_SLOTS,
    CONF_DEPARTURE_MARGIN,
    DEFAULT_DEPARTURE_MARGIN,
    CONF_CATCH_UP_PRICE,
    DEFAULT_CATCH_UP_PRICE,
    REPLAN_LOST_MINUTES,
    CATCH_UP_LOST_MINUTES,
    CATCH_UP_HEADROOM_SECONDS,
    CATCH_UP_DECLINED_SECONDS,
    NOMINAL_VOLTAGE,
    DEFAULT_CURRENCY,
    DEFAULT_LOSS,
    DEFAULT_DEPARTURE_TIME,
    DEFAULT_TARGET_SOC,
    DEFAULT_MIN_SOC,
    DEFAULT_PRICE_LIMIT_1,
    DEFAULT_TARGET_SOC_1,
    DEFAULT_PRICE_LIMIT_2,
    DEFAULT_TARGET_SOC_2,
    REFRESH_NEVER,
    REFRESH_30_MIN,
    REFRESH_AT_TARGET,
    LEARNING_CHARGER_LOSS,
    LEARNING_CONFIDENCE,
    LEARNING_SESSIONS,
    LEARNING_MEASUREMENTS,
    LEARNING_LOCKED,
    LEARNING_HISTORY,
    LEARNING_LAST_REFRESH,
    LEARNING_PRICE_ARRIVAL,
    LEARNING_MODEL_VERSION,
    CURRENT_LEARNING_MODEL,
    MIN_LEARNED_LOSS,
    MAX_LEARNED_LOSS,
    MIN_LEARNING_WINDOW_SOC,
    LEARNING_CHARGE_POWER,
    LEARNING_POWER_SAMPLES,
    MIN_POWER_SAMPLES,
    MIN_OBSERVED_POWER_KW,
    MAX_OBSERVED_POWER_KW,
    MIN_POWER_SAMPLE_KW,
    REFRESH_1_HOUR,
    REFRESH_2_HOURS,
    REFRESH_3_HOURS,
    REFRESH_4_HOURS,
    REFRESH_AT_TARGET,
    ENTITY_TARGET_SOC,
    ENTITY_MIN_SOC,
    ENTITY_PRICE_LIMIT_1,
    ENTITY_TARGET_SOC_1,
    ENTITY_PRICE_LIMIT_2,
    ENTITY_TARGET_SOC_2,
    ENTITY_DEPARTURE_TIME,
    ENTITY_DEPARTURE_OVERRIDE,
    ENTITY_SMART_SWITCH,
    ENTITY_TARGET_OVERRIDE,
    ENTITY_PRICE_EXTRA_FEE,
    ENTITY_PRICE_VAT,
    ENTITY_DEBUG_CURRENT_TIME,
    ENTITY_DEBUG_DEPARTURE_TIME,
    ENTITY_DEBUG_CURRENT_SOC,
    ENTITY_DEBUG_TARGET_SOC,
)

# Imports for Real-time Safety safety
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.core import callback
from time import perf_counter

# Imports from helper modules
from .image_generator import generate_report_image, generate_plan_image
from .planner import (
    catch_up_price_ok,
    generate_charging_plan,
    calculate_load_balancing,
    analyze_prices,
    get_effective_charger_loss,
)
from .session_manager import SessionManager
from .snapshot_manager import SnapshotManager

_LOGGER = logging.getLogger(__name__)

# How long to let a car charge-limit write settle before treating a
# disagreement as real. The car reports its limit only when it next phones
# home; a 41-minute delay was observed on a confirmed-good write.
CAR_LIMIT_GRACE = timedelta(minutes=45)

# How long calendar events are reused before re-fetching. The fetch is a
# blocking service call and departure times do not move minute to minute.
CALENDAR_CACHE_TTL = timedelta(minutes=5)


class EVSmartChargerCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API and calculating charging logic."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.entry = entry
        self.hass = hass

        # Track startup time for grace period
        self._startup_time = datetime.now()

        # Internal state
        self.previous_plugged_state = False
        self._last_unknown_plugged_state: str | None = None
        self.user_settings = {}  # Storage for UI inputs
        self.learning_state = {}  # Learning state (initialized after config loaded)
        
        # Session & Logging Management
        self.session_manager = SessionManager(hass)
        
        # Snapshot Management for debugging
        self.snapshot_manager = SnapshotManager(hass, entry.entry_id)
        self._actions_this_update = []  # Track actions taken in current update

        # Scheduling state

        # Scheduling state
        self._last_scheduled_end = None  # Track end of planned charging for buffer

        # Refresh Logic
        self._last_car_refresh_time = None
        self._refresh_trigger_timestamp = None
        self._soc_before_refresh = None
        self._sensor_soc_at_refresh = None

        # State tracking to prevent API spamming
        self._last_applied_amps = -1
        self._limiter_close_failed_at = None
        self._last_applied_state = None  # "charging" or "paused"
        self._last_applied_car_limit = -1
        # Diagnostics for the two ways this integration can silently drift
        # from reality: a car limit we believe we set but the car did not
        # take, and an amp reading we substitute when the car stops drawing.
        self._car_limit_drift_logged = False
        self._car_limit_write_time = None
        self._amps_fallback_since = None
        self._amps_fallback_logged = False
        # Public mirrors of the two drift detectors, so they can be surfaced as
        # entities instead of living only in the log.
        self.car_limit_drift_active = False
        self.car_limit_reported = None
        self.charge_estimate_drift_active = False

        # Virtual SoC Estimator
        self._virtual_soc = 0.0
        self._last_update_time = datetime.now()
        self._last_sensor_soc = None  # Track last raw sensor value to detect real updates

        # Efficiency measurement anchors.
        #
        # Learning compares the SoC the model predicted against the SoC the car
        # actually reports, but the car reports only when it next phones home —
        # measured at 41 minutes on a confirmed-good write. Comparing a live
        # estimate against a reading of unknown age is meaningless, so both ends
        # of a measurement are pinned to *real* sensor readings instead: the
        # window runs from one reported SoC to the next, and any constant
        # reporting lag cancels between them.
        self._anchor_sensor_soc = None  # Reported SoC that opened the window
        self._anchor_time = None
        self._anchor_loss_used = None  # Effective loss the estimator ran with
        self._anchor_suspect = False  # Window contains data we should not learn from

        # Locked Plan: Lock plan once charging starts to prevent recalculation with stale SoC
        self._locked_plan = None
        self._locked_plan_soc = None  # SoC when plan was locked

        # Charging time lost to house load, and catching it up.
        # See _track_lost_time and _apply_catch_up.
        self._locked_plan_target = None
        self._reset_lost_time()

        # New Flag: Tracks if user explicitly moved the Next Session slider
        self.manual_override_active = False

        # New Flag: Tracks if user explicitly moved the Next Session slider
        self.manual_override_active = False

        # Real-time Safety Listeners
        self._safety_listeners = []
        self._debounce_unsub = None
        self._last_p1_update = datetime.min

        # Overload prevention tracking
        self._last_overload_check_time = None

        # Safety-cutoff damping. See _charger_currents_for_balancing and the
        # cutoff block in _apply_charger_control for why each exists.
        self._last_limiter_write_time = None  # tz-aware UTC
        self._limiter_write_meter = None  # (p1_l1, p1_l2, p1_l3) at that write
        self._cutoff_pending_since = None
        self._safety_hold_until = None

        # Idle assist: granting current because the car is asking for a session
        # after the plan is done. Minutes are budgeted per plugged-in session.
        self._idle_assist_active = False
        self._idle_assist_minutes = 0.0
        self._idle_assist_last_tick = None

        # Calendar cache (see _async_get_calendar_events)
        self._calendar_events = []
        self._calendar_cache_time = None

        # Guards set_user_input against queuing a refresh while one is running
        self._in_update = False

        # Cumulative energy meter baseline, and which rung of the measurement
        # chain last answered (surfaced on the virtual SoC sensor)
        self._last_energy_reading = None
        self.energy_source = "none"

        # What the scheduling bought for *this* session, held steady while it
        # runs. The planner re-costs only the energy still to be pulled, so its
        # own figure decays to zero as the session delivers — true as a forecast
        # of what is left, useless as the answer to "what did waiting save me".
        self.session_savings = None
        self.session_savings_planned = None
        self.session_savings_baseline = None
        self._session_savings_kwh = 0.0

        # Recorded when a debug dump is written, so the sensor reporting it does
        # not have to stat the filesystem from the event loop on every update
        self._last_debug_dump_path = None
        self._last_debug_dump_size = None
        self._last_debug_dump_time = None

        # True until the first price observation, so a restart is not mistaken
        # for tomorrow's prices arriving at the moment Home Assistant came up
        self._price_arrival_priming = True

        # Automatic image generation tracking
        self._last_plan_image_signature = None
        self._last_report_generated = False

        # Persistence
        self.store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self._data_loaded = False

        # Helper to get config from Options (new) or Data (initial)
        def get_conf(key, default=None):
            return entry.options.get(key, entry.data.get(key, default))

        # Initialize user_settings with default values
        # These will be overwritten by persisted values in _load_data if they exist
        # NOTE: Do NOT read these from entry.data/options - they are user settings, not config!
        self.user_settings[ENTITY_DEPARTURE_TIME] = time(7, 0)
        self.user_settings[ENTITY_TARGET_SOC] = DEFAULT_TARGET_SOC
        self.user_settings[ENTITY_MIN_SOC] = DEFAULT_MIN_SOC
        self.user_settings[ENTITY_PRICE_LIMIT_1] = DEFAULT_PRICE_LIMIT_1
        self.user_settings[ENTITY_TARGET_SOC_1] = DEFAULT_TARGET_SOC_1
        self.user_settings[ENTITY_PRICE_LIMIT_2] = DEFAULT_PRICE_LIMIT_2
        self.user_settings[ENTITY_TARGET_SOC_2] = DEFAULT_TARGET_SOC_2

        # Config Variables passed to planner
        self.config_settings = {
            "max_fuse": float(get_conf(CONF_MAX_FUSE)),
            "charger_loss": float(get_conf(CONF_CHARGER_LOSS)),
            "car_capacity": float(get_conf(CONF_CAR_CAPACITY)),
            "currency": get_conf(CONF_CURRENCY, DEFAULT_CURRENCY),
            "has_price_sensor": bool(get_conf(CONF_PRICE_SENSOR)),
            # Both default off: an existing install keeps choosing slots the
            # way it always has until the user opts in.
            "contiguous_charging": bool(get_conf(CONF_CONTIGUOUS_CHARGING, False)),
            "prefer_late_slots": bool(get_conf(CONF_PREFER_LATE_SLOTS, False)),
            "departure_margin_minutes": float(
                get_conf(CONF_DEPARTURE_MARGIN, DEFAULT_DEPARTURE_MARGIN) or 0
            ),
            "catch_up_price_percent": float(
                get_conf(CONF_CATCH_UP_PRICE, DEFAULT_CATCH_UP_PRICE) or 0
            ),
            # Off by default, and inert without a charger status sensor, so an
            # existing install behaves exactly as before.
            "idle_request_assist": bool(
                get_conf(CONF_IDLE_REQUEST_ASSIST, DEFAULT_IDLE_REQUEST_ASSIST)
            ),
            "idle_assist_max_minutes": float(
                get_conf(CONF_IDLE_ASSIST_MAX_MINUTES, DEFAULT_IDLE_ASSIST_MAX_MINUTES)
                or DEFAULT_IDLE_ASSIST_MAX_MINUTES
            ),
        }

        self.car_capacity = self.config_settings["car_capacity"]
        self.currency = self.config_settings["currency"]

        # Initialize learning state with config defaults
        configured_loss = float(get_conf(CONF_CHARGER_LOSS, DEFAULT_LOSS))
        self.learning_state = {
            LEARNING_CHARGER_LOSS: configured_loss,
            LEARNING_CONFIDENCE: 0,
            LEARNING_SESSIONS: 0,
            LEARNING_MEASUREMENTS: 0,
            LEARNING_LOCKED: False,
            LEARNING_HISTORY: [],
            LEARNING_LAST_REFRESH: None,
            LEARNING_PRICE_ARRIVAL: [],  # Track when tomorrow's prices arrive
            LEARNING_MODEL_VERSION: CURRENT_LEARNING_MODEL,
            LEARNING_CHARGE_POWER: None,
            LEARNING_POWER_SAMPLES: 0,
        }
        
        # Track when we last saw tomorrow's prices
        self._last_tomorrow_valid = False

        # Key Mappings
        self.conf_keys = {
            "p1_l1": get_conf(CONF_P1_L1),
            "p1_l2": get_conf(CONF_P1_L2),
            "p1_l3": get_conf(CONF_P1_L3),
            "car_soc": get_conf(CONF_CAR_SOC_SENSOR),
            "car_plugged": get_conf(CONF_CAR_PLUGGED_SENSOR),
            "car_limit": get_conf(CONF_CAR_CHARGING_LEVEL_ENTITY),
            "car_svc": get_conf(CONF_CAR_LIMIT_SERVICE),
            "car_target_ent": get_conf(
                CONF_CAR_ENTITY_ID
            ),  # Shared Entity for Limit AND Refresh
            "price": get_conf(CONF_PRICE_SENSOR),
            "calendar": get_conf(CONF_CALENDAR_ENTITY),
            "zap_limit": get_conf(CONF_ZAPTEC_LIMITER),
            "zap_switch": get_conf(CONF_ZAPTEC_SWITCH),
            "zap_resume": get_conf(CONF_ZAPTEC_RESUME),
            "zap_stop": get_conf(CONF_ZAPTEC_STOP),
            "ch_l1": get_conf(CONF_CHARGER_CURRENT_L1),
            "ch_l2": get_conf(CONF_CHARGER_CURRENT_L2),
            "ch_l3": get_conf(CONF_CHARGER_CURRENT_L3),
            "charger_power": get_conf(CONF_CHARGER_POWER_SENSOR),
            "charger_energy": get_conf(CONF_CHARGER_ENERGY_SENSOR),
            "charger_status": get_conf(CONF_CHARGER_STATUS_SENSOR),
            "refresh_svc": get_conf(CONF_CAR_REFRESH_ACTION),
            "refresh_int": get_conf(CONF_CAR_REFRESH_INTERVAL),
        }

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=30),
        )

    def async_setup_listeners(self):
        """Set up event listeners for real-time safety."""
        # Listen to P1 sensor changes used for load balancing
        p1_sensors = [
            self.conf_keys["p1_l1"],
            self.conf_keys["p1_l2"],
            self.conf_keys["p1_l3"],
        ]
        # Filter out None values
        p1_sensors = [s for s in p1_sensors if s]

        if p1_sensors:
            _LOGGER.debug(f"Setting up real-time safety listeners for: {p1_sensors}")
            self._safety_listeners.append(
                async_track_state_change_event(
                    self.hass, p1_sensors, self._async_p1_update_callback
                )
            )

    def async_shutdown(self):
        """Cancel listeners and timers to clean up."""
        for unsub in self._safety_listeners:
            unsub()
        self._safety_listeners = []

        if self._debounce_unsub:
            self._debounce_unsub()
            self._debounce_unsub = None

    @callback
    def _async_p1_update_callback(self, event):
        """Handle P1 meter state changes with debouncing."""
        now = datetime.now()
        
        # Debounce: Ensure we don't update more than once every 2 seconds
        # unless an update is already scheduled.
        time_since = (now - self._last_p1_update).total_seconds()
        
        if time_since < 2.0:
            # If we recently updated, schedule a delayed update if not already scheduled
            if not self._debounce_unsub:
                delay = 2.0 - time_since
                self._debounce_unsub = self.hass.loop.call_later(
                    delay, self._async_scheduled_refresh
                )
            return

        # If enough time passed, update immediately
        self._async_scheduled_refresh()

    @callback
    def _async_scheduled_refresh(self):
        """Trigger the actual refresh."""
        self._debounce_unsub = None
        self._last_p1_update = datetime.now()
        # Request refresh (schedule it since we can't await in a callback)
        self.hass.async_create_task(self.async_request_refresh())

    def _add_log(self, message: str):
        """Add an entry to the action log."""
        self.session_manager.add_log(message)
        # Also track for this update's snapshot
        self._actions_this_update.append(message)

    async def _load_data(self):
        """Load persisted settings from disk with robust error handling."""
        if self._data_loaded:
            return

        try:
            # Load snapshots for debugging
            await self.snapshot_manager.async_load()
            
            data = await self.store.async_load()
            if data:
                self.manual_override_active = data.get("manual_override_active", False)
                self.session_manager.load_from_dict(data)

                # Load learning state
                learning_data = data.get("learning_state", {})
                if learning_data:
                    stored_model = learning_data.get(LEARNING_MODEL_VERSION, 1)
                    if stored_model < CURRENT_LEARNING_MODEL:
                        # Keep the price-arrival history — that one is a plain
                        # observation and stays valid across model changes — but
                        # drop everything fitted by the old estimator.
                        self._migrate_learning_state(learning_data, stored_model)
                    else:
                        self.learning_state.update(learning_data)
                    _LOGGER.info(
                        "Loaded learning state: loss=%.1f%%, confidence=%d/10, "
                        "sessions=%d, measurements=%d, locked=%s",
                        self.learning_state.get(LEARNING_CHARGER_LOSS, 0),
                        self.learning_state.get(LEARNING_CONFIDENCE, 0),
                        self.learning_state.get(LEARNING_SESSIONS, 0),
                        self.learning_state.get(LEARNING_MEASUREMENTS, 0),
                        self.learning_state.get(LEARNING_LOCKED, False),
                    )

                settings = data.get("user_settings", {})

                # Robustly parse time objects (Fix for str vs time error)
                for key in [ENTITY_DEPARTURE_TIME, ENTITY_DEPARTURE_OVERRIDE]:
                    if key in settings and settings[key]:
                        try:
                            val = settings[key]
                            # If it's a string from JSON, parse it
                            if isinstance(val, str):
                                parts = val.split(":")
                                settings[key] = time(int(parts[0]), int(parts[1]))
                        except Exception:
                            _LOGGER.warning(
                                f"Failed to parse saved time for {key}, resetting to default."
                            )
                            settings.pop(key, None)

                self.user_settings.update(settings)
                self._add_log("System started. Settings and Log loaded.")
        except Exception as e:
            _LOGGER.error(f"Failed to load EV settings: {e}")

        self._data_loaded = True

    def _migrate_learning_state(self, learning_data: dict, stored_model: int):
        """Discard learned values fitted by an older estimator.

        The learned loss is only meaningful relative to the estimator that
        produced the error signal. Carrying it across a change to that
        estimator would keep a number that was never measuring what its name
        claims, and — worse — a stored `locked` flag would stop the corrected
        loop from ever re-deriving it.
        """
        configured_loss = self.learning_state[LEARNING_CHARGER_LOSS]
        preserved = learning_data.get(LEARNING_PRICE_ARRIVAL, [])

        # Observed charge power is a direct measurement of the hardware rather
        # than a value fitted by the loss estimator, so it normally carries
        # across a model change untouched.
        #
        # Model 3 is the exception, and the reason it exists: it marks a change
        # in *what was being measured*. An installation can be pointed at the
        # wrong current sensors — a charger that publishes both its allocated
        # current and its actual draw makes this easy to get wrong — and the
        # allocated figure is a ceiling, not a measurement. Averaging it
        # produces a confident, wrong number (here: exactly 3 x 230 V x 16 A)
        # that no amount of subsequent good data will pull down quickly, because
        # it arrives as one sample against thousands. So it has to go with the
        # rest, and be re-derived from whatever the corrected configuration
        # actually reads.
        power_source_changed = stored_model < 3
        preserved_power = None if power_source_changed else learning_data.get(LEARNING_CHARGE_POWER)
        preserved_samples = 0 if power_source_changed else learning_data.get(LEARNING_POWER_SAMPLES, 0)
        if power_source_changed and learning_data.get(LEARNING_CHARGE_POWER):
            _LOGGER.warning(
                "Observed charge power (%.2f kW over %d samples) was measured "
                "through the previous energy-measurement configuration and has "
                "been discarded; plans fall back to the fuse estimate until it "
                "is re-derived.",
                learning_data.get(LEARNING_CHARGE_POWER, 0.0),
                learning_data.get(LEARNING_POWER_SAMPLES, 0),
            )

        _LOGGER.warning(
            "Efficiency learning state was fitted by model v%d (current v%d) and "
            "has been reset: loss %.1f%% / confidence %s / sessions %s discarded, "
            "restarting from the configured %.1f%%. Price-arrival history kept.",
            stored_model,
            CURRENT_LEARNING_MODEL,
            learning_data.get(LEARNING_CHARGER_LOSS, 0.0),
            learning_data.get(LEARNING_CONFIDENCE, 0),
            learning_data.get(LEARNING_SESSIONS, 0),
            configured_loss,
        )

        self.learning_state.update({
            LEARNING_CHARGER_LOSS: configured_loss,
            LEARNING_CONFIDENCE: 0,
            LEARNING_SESSIONS: 0,
            LEARNING_MEASUREMENTS: 0,
            LEARNING_LOCKED: False,
            LEARNING_HISTORY: [],
            LEARNING_LAST_REFRESH: None,
            LEARNING_PRICE_ARRIVAL: preserved,
            LEARNING_MODEL_VERSION: CURRENT_LEARNING_MODEL,
            LEARNING_CHARGE_POWER: preserved_power,
            LEARNING_POWER_SAMPLES: preserved_samples,
        })
        self._add_log(
            "Efficiency learning reset: stored values came from an older "
            f"estimator. Restarting from {configured_loss:.1f}% loss."
        )

    def _save_data(self):
        """Schedule save of settings to disk."""

        def data_to_save():
            clean_settings = self.user_settings.copy()
            for key, val in clean_settings.items():
                if isinstance(val, time):
                    clean_settings[key] = val.strftime("%H:%M")

            # Prepare learning state for saving
            learning_to_save = self.learning_state.copy()
            if LEARNING_LAST_REFRESH in learning_to_save and learning_to_save[LEARNING_LAST_REFRESH]:
                # Convert datetime to ISO string
                if isinstance(learning_to_save[LEARNING_LAST_REFRESH], datetime):
                    learning_to_save[LEARNING_LAST_REFRESH] = learning_to_save[LEARNING_LAST_REFRESH].isoformat()

            data = {
                "manual_override_active": self.manual_override_active,
                "user_settings": clean_settings,
                "learning_state": learning_to_save,
            }
            data.update(self.session_manager.to_dict())
            return data

        self.store.async_delay_save(data_to_save, 1.0)

    def set_user_input(self, key: str, value, internal: bool = False):
        """Update a user setting from the UI."""
        _LOGGER.debug(f"Setting user input: {key} = {value} (type: {type(value)})")
        self.user_settings[key] = value

        if not internal:
            # Format time objects properly for logging
            if isinstance(value, time):
                value_str = value.strftime("%H:%M")
            else:
                value_str = str(value)
            
            # Use friendly names in log
            friendly_names = {
                ENTITY_DEPARTURE_TIME: "Standard Departure Time",
                ENTITY_DEPARTURE_OVERRIDE: "Next Session Departure",
                ENTITY_TARGET_SOC: "Target SoC",
                ENTITY_MIN_SOC: "Minimum SoC",
                ENTITY_PRICE_LIMIT_1: "Price Limit 1",
                ENTITY_TARGET_SOC_1: "Target SoC 1",
                ENTITY_PRICE_LIMIT_2: "Price Limit 2",
                ENTITY_TARGET_SOC_2: "Target SoC 2",
                ENTITY_TARGET_OVERRIDE: "Next Session Target SoC",
            }
            friendly_key = friendly_names.get(key, key)
            self._add_log(f"{friendly_key} changed to {value_str}")

        if key == ENTITY_TARGET_OVERRIDE and not internal:
            self.manual_override_active = True
            self._add_log("Manual Override Mode Activated.")
            # Clear locked plan when user manually changes target
            self._locked_plan = None
            self._locked_plan_soc = None

        self._save_data()

        # Called from inside _async_update_data during plug/unplug handling,
        # where scheduling another refresh just queues a redundant pass — the
        # update already in flight picks the new value up.
        if self.data and not self._in_update:
            self.hass.async_create_task(self.async_refresh())

    def clear_manual_override(self):
        """Called by the Clear Override button."""
        _LOGGER.info("Manual override cleared by user.")
        self._add_log("Manual override cleared. Reverting to Smart Logic.")
        self.manual_override_active = False

        std_target = self.user_settings.get(ENTITY_TARGET_SOC, 80)
        self.user_settings[ENTITY_TARGET_OVERRIDE] = std_target

        self._save_data()

        if self.data and not self._in_update:
            self.hass.async_create_task(self.async_refresh())

    async def async_trigger_report_generation(self):
        """Manually trigger image generation for the current or last session."""
        report = None
        if self.session_manager.current_session:
            _LOGGER.info("Generating report for ACTIVE session.")
            report = self.session_manager.calculate_session_totals(self.currency)
            if report:
                report["end_time"] = datetime.now().isoformat()
        elif self.session_manager.last_session_data:
            _LOGGER.info("Regenerating report for LAST FINISHED session.")
            report = self.session_manager.last_session_data

        if report:
            save_path = self.hass.config.path(
                "www", "ev_optimizer_last_session.png"
            )
            await self.hass.async_add_executor_job(
                generate_report_image, report, save_path
            )
            self._add_log("Report Image Generated")
        else:
            _LOGGER.warning("No session data available to generate report.")

    async def async_trigger_plan_image_generation(self):
        """Manually trigger image generation for the current charging plan."""
        if not self.data or "charging_schedule" not in self.data:
            _LOGGER.warning("No charging plan data available to generate image.")
            return

        # Inject fee settings into data passed to image gen
        data_with_fees = self.data.copy()
        data_with_fees[ENTITY_PRICE_EXTRA_FEE] = self.user_settings.get(
            ENTITY_PRICE_EXTRA_FEE, 0.0
        )
        data_with_fees[ENTITY_PRICE_VAT] = self.user_settings.get(ENTITY_PRICE_VAT, 0.0)

        save_path = self.hass.config.path("www", "ev_optimizer_plan.png")
        await self.hass.async_add_executor_job(
            generate_plan_image, data_with_fees, save_path
        )
        self._add_log("Plan Image Generated")

    def _get_plan_signature(self, plan: dict) -> str:
        """Generate a signature from a plan to detect meaningful changes.
        
        This helps avoid regenerating the same plan image multiple times.
        Signature includes: departure time, target SoC, charging schedule slots, summary.
        """
        import hashlib
        import json
        
        # Extract key fields that define a unique plan
        signature_data = {
            "departure_time": plan.get("plan_departure_time", ""),
            "planned_target_soc": plan.get("planned_target_soc", 0),
            "charging_summary": plan.get("charging_summary", ""),
            "should_charge_now": plan.get("should_charge_now", False),
            # Include charging schedule (simplified to start times and active status)
            "schedule": [
                {"start": slot.get("start", ""), "active": slot.get("active", False)}
                for slot in plan.get("charging_schedule", [])
            ]
        }
        
        # Create hash of the signature data
        signature_str = json.dumps(signature_data, sort_keys=True)
        return hashlib.md5(signature_str.encode()).hexdigest()

    async def _auto_generate_plan_image_if_needed(self, plan: dict, is_locked: bool):
        """Automatically generate plan image when appropriate.
        
        Generates image when:
        - Car is plugged in
        - Plan is newly generated (not from locked state)
        - Plan is not waiting for prices
        - Plan has actually changed (different signature)
        """
        # Don't generate for locked plans (charging already started, no changes)
        if is_locked:
            return
        
        # Don't generate if waiting for prices (incomplete plan)
        is_waiting = "Waiting for additional price data" in plan.get("charging_summary", "")
        if is_waiting:
            _LOGGER.debug("⏭️  Skipping plan image: waiting for prices")
            return
        
        # Don't generate if no charging schedule (nothing to show)
        if "charging_schedule" not in plan or not plan["charging_schedule"]:
            return
        
        # Check if plan has changed
        current_signature = self._get_plan_signature(plan)
        if current_signature == self._last_plan_image_signature:
            _LOGGER.debug("⏭️  Skipping plan image: plan unchanged")
            return
        
        # Generate the image
        try:
            _LOGGER.info("📸 Auto-generating plan image (plan changed)")
            
            # Inject fee settings
            data_with_fees = self.data.copy() if self.data else plan.copy()
            data_with_fees.update(plan)
            data_with_fees[ENTITY_PRICE_EXTRA_FEE] = self.user_settings.get(
                ENTITY_PRICE_EXTRA_FEE, 0.0
            )
            data_with_fees[ENTITY_PRICE_VAT] = self.user_settings.get(ENTITY_PRICE_VAT, 0.0)

            save_path = self.hass.config.path("www", "ev_optimizer_plan.png")
            await self.hass.async_add_executor_job(
                generate_plan_image, data_with_fees, save_path
            )
            
            # Update signature to avoid regenerating
            self._last_plan_image_signature = current_signature
            self._add_log("Plan Image Auto-Generated")
            
        except Exception as e:
            _LOGGER.warning(f"Could not auto-generate plan image: {e}")

    async def _async_update_data(self):
        """Update data via library."""
        start_time = perf_counter()

        if not self._data_loaded:
            await self._load_data()

        self._in_update = True
        try:
            data = self._fetch_sensor_data()
            data.update(self.user_settings)

            # Bookkeeping that nothing downstream depends on.
            try:
                self._track_price_arrival(data.get("price_data", {}))
                self._check_car_limit_drift()
            except Exception:
                _LOGGER.exception("Price/limit bookkeeping failed; continuing")

            data["calendar_events"] = await self._async_get_calendar_events()

            await self._handle_plugged_event(data["car_plugged"], data)
            # Save last_sensor_soc BEFORE _update_virtual_soc modifies it, so we can detect
            # real sensor changes after the fact (the function updates _last_sensor_soc internally).
            _prev_sensor_soc = self._last_sensor_soc
            trust_sensor_period = self._update_virtual_soc(data)
            data["car_soc"] = self._virtual_soc
            data["virtual_soc"] = self._virtual_soc
            data["reported_soc"] = self._last_sensor_soc
            data["soc_sensor_refresh"] = trust_sensor_period

            self._observe_charge_power(data)

            # Load balancing is the safety loop. If it cannot be computed we
            # must not guess high — an unknown house load with the charger left
            # at full current is how the main fuse trips.
            try:
                balancing_inputs, data["charger_reading_stale"] = (
                    self._charger_currents_for_balancing(data)
                )
                data["max_available_current"] = calculate_load_balancing(
                    balancing_inputs, self.config_settings["max_fuse"]
                )
            except Exception:
                _LOGGER.exception(
                    "Load balancing failed; treating available current as 0 A "
                    "so the charger backs off rather than holding its last value"
                )
                data["max_available_current"] = 0.0

            data["current_price_status"] = analyze_prices(
                data["price_data"].get("today", [])
            )

            # Planning must not be able to take the control path down with it.
            # An exception here used to abort the whole update, which skipped
            # _apply_charger_control entirely — leaving the charger holding its
            # last commanded current while load balancing stopped responding to
            # house load. Degrading to a stale-but-time-limited plan keeps the
            # safety loop alive.
            degraded_reason = None
            try:
                plan = await self._resolve_plan(
                    self._planning_data(data), _prev_sensor_soc
                )
                self._apply_catch_up(data, plan)
            except Exception as err:
                degraded_reason = f"planning failed: {err}"
                _LOGGER.exception(
                    "Charging plan generation failed; falling back to the last "
                    "known plan so load balancing keeps running"
                )
                plan = self._degraded_plan()

            data["update_degraded"] = degraded_reason
            data.update(plan)
            self._track_session_savings(data)

            # From here on every step is best-effort. None of them may stop the
            # charger from being commanded — that is the one thing this update
            # exists to do.
            try:
                await self._manage_car_refresh(data, plan)
            except Exception:
                _LOGGER.exception("Car refresh handling failed; continuing")

            await self._apply_charger_control(data, plan)

            try:
                self._track_lost_time(data, plan)
            except Exception:
                _LOGGER.exception("Lost-time tracking failed; continuing")

            try:
                self._record_session_data(data)
            except Exception:
                _LOGGER.exception("Recording session data failed; continuing")

            data["action_log"] = self.session_manager.action_log
            data["last_session_data"] = self.session_manager.last_session_data

            # Capture snapshot for debugging (async, non-blocking)
            try:
                await self.snapshot_manager.capture_snapshot(
                    coordinator_data=data,
                    plan=plan,
                    actions_taken=self._actions_this_update.copy() if self._actions_this_update else None
                )
            except Exception:
                _LOGGER.exception("Snapshot capture failed; continuing")
            self._actions_this_update = []  # Reset for next update

            # Performance Logging
            duration = perf_counter() - start_time
            data["latency_ms"] = round(duration * 1000, 2)
            _LOGGER.debug(f"Data Update & Logic completed in {duration:.4f}s")

            return data

        except Exception as err:
            _LOGGER.error(f"Error in EV Coordinator: {err}")
            raise UpdateFailed(f"Error communicating with API: {err}")
        finally:
            self._in_update = False

    async def _async_get_calendar_events(self) -> list:
        """Fetch upcoming calendar events, cached.

        This is a blocking service call that may go out over the network, and it
        used to run inside every single coordinator update — up to once every
        10 s once the P1 listener starts requesting refreshes, against a 30 s
        base interval. Departure times do not move on that timescale.

        A failed fetch returns the previous events rather than an empty list. An
        empty list is not a neutral value here: downstream it reads as "no
        calendar entry", which moves departure back to the manual time and
        rewrites the plan. Holding the last known answer through a transient
        outage is the safer default.
        """
        cal_entity = self.conf_keys.get("calendar")
        if not cal_entity:
            # No calendar configured at all — a normal setup, not a failure.
            return []

        now = datetime.now()
        if (
            self._calendar_cache_time is not None
            and now - self._calendar_cache_time < CALENDAR_CACHE_TTL
        ):
            return self._calendar_events

        try:
            resp = await self.hass.services.async_call(
                "calendar",
                "get_events",
                {
                    "entity_id": cal_entity,
                    "start_date_time": now.isoformat(),
                    "end_date_time": (now + timedelta(hours=48)).isoformat(),
                },
                blocking=True,
                return_response=True,
            )
        except Exception as e:
            _LOGGER.warning(
                "Failed to fetch calendar events from %s (%s); keeping the "
                "%d event(s) from the last successful fetch",
                cal_entity, e, len(self._calendar_events),
            )
            return self._calendar_events

        if resp and cal_entity in resp:
            self._calendar_events = resp[cal_entity].get("events", [])
            self._calendar_cache_time = now
        elif resp is not None:
            # A well-formed response that simply holds no events for this
            # entity: the calendar really is empty for the next 48h.
            self._calendar_events = []
            self._calendar_cache_time = now
        else:
            _LOGGER.debug(
                "Calendar %s returned no response; keeping cached events",
                cal_entity,
            )

        return self._calendar_events

    def _degraded_plan(self) -> dict:
        """A plan to fall back on when generation failed.

        Prefers the last plan that worked. That plan carries its own schedule
        with slot end times, and _update_locked_plan_status re-evaluates
        should_charge_now against the clock, so reusing it is self-limiting
        rather than open-ended — it stops charging when its slots run out even
        if planning never recovers.

        With no previous plan to fall back on, the answer is not to charge.
        """
        previous = self.data or {}
        if previous.get("charging_schedule"):
            plan = {
                "should_charge_now": previous.get("should_charge_now", False),
                "scheduled_start": previous.get("scheduled_start"),
                "planned_target_soc": previous.get("planned_target_soc", 80),
                "charging_schedule": previous.get("charging_schedule", []),
                "session_end_time": previous.get("session_end_time"),
                "plan_departure_time": previous.get("plan_departure_time"),
                "charging_summary": (
                    "⚠️ Plan generation failed — continuing on the previous "
                    "schedule. Charging will stop when it runs out."
                ),
            }
            return self._update_locked_plan_status(plan)

        return {
            "should_charge_now": False,
            "scheduled_start": None,
            "planned_target_soc": self.user_settings.get(ENTITY_TARGET_SOC, 80),
            "charging_schedule": [],
            "charging_summary": (
                "⚠️ Plan generation failed and there is no previous schedule "
                "to fall back on. Not charging."
            ),
        }

    async def _resolve_plan(self, data: dict, _prev_sensor_soc):
        """Produce the charging plan for this cycle.

        Either the locked plan carried forward, or a freshly generated one.
        Extracted so the caller can contain a failure here without losing
        the charger-control step that follows it.
        """
        # Get expected price arrival time from learning
        expected_price_time = self._get_expected_price_arrival_time()

        # Check if sensor SoC has actually updated (unlock plan if it has).
        # Compare the sensor value BEFORE _update_virtual_soc ran (_prev_sensor_soc)
        # against the sensor value AFTER (_last_sensor_soc). Both are set by
        # _update_virtual_soc, so comparing them correctly detects a real sensor change.
        # (The old approach compared data["car_soc"] == _virtual_soc against _last_sensor_soc,
        # both of which were already updated to the same value, so the diff was always 0.)
        sensor_soc_updated = False
        if _prev_sensor_soc is not None and self._last_sensor_soc is not None:
            if abs(self._last_sensor_soc - _prev_sensor_soc) > 0.5:  # >0.5% change
                sensor_soc_updated = True
                _LOGGER.info(
                    "🔓 SoC sensor updated (%.1f%% → %.1f%%), unlocking plan",
                    _prev_sensor_soc, self._last_sensor_soc
                )
                self._locked_plan = None
                self._locked_plan_soc = None

        # Use locked plan if available and sensor hasn't updated
        if self._locked_plan is not None and not sensor_soc_updated:
            # Unlock if the locked plan is waiting for prices (should regenerate)
            locked_is_waiting = "Waiting for additional price data" in self._locked_plan.get("charging_summary", "")
            if locked_is_waiting:
                _LOGGER.info("🔓 Locked plan is waiting for prices - unlocking to regenerate")
                self._locked_plan = None
                self._locked_plan_soc = None

        # Safety: if locked plan says "Target reached" but virtual_soc is significantly
        # below the target, the SoC sensor must have corrected downward (BMS recalibration
        # or a stale sensor). Clear the lock so a proper charge plan is generated.
        if self._locked_plan is not None:
            locked_target = float(self._locked_plan.get("planned_target_soc", 0))
            locked_summary = self._locked_plan.get("charging_summary", "")
            if "Target reached" in locked_summary and self._virtual_soc < locked_target - 5:
                _LOGGER.warning(
                    "⚠️ Locked plan says 'Target reached' but virtual_soc %.1f%% is "
                    "%.1f%% below target %.1f%% — clearing stale maintenance lock",
                    self._virtual_soc, locked_target - self._virtual_soc, locked_target,
                )
                self._locked_plan = None
                self._locked_plan_soc = None
                sensor_soc_updated = True

        if self._locked_plan is not None and not sensor_soc_updated:
            _LOGGER.debug(
                "🔒 Using locked plan (locked at %.1f%% SoC, current virtual: %.1f%%)",
                self._locked_plan_soc, self._virtual_soc
            )
            plan = self._locked_plan.copy()
            # Update should_charge_now based on current time and schedule
            plan = self._update_locked_plan_status(plan)
            plan_is_locked = True
        else:
            # Generate new plan
            plan = generate_charging_plan(
                data, self.config_settings, self.manual_override_active, 
                learning_state=self.learning_state, 
                overload_prevention_minutes=self.session_manager.overload_prevention_minutes,
                expected_price_time=expected_price_time
            )
            plan_is_locked = False
            
            # Lock the plan when charging starts for the first time
            # BUT: Don't lock "waiting for prices" plans - they need to be regenerated when prices arrive
            is_waiting_for_prices = "Waiting for additional price data" in plan.get("charging_summary", "")
            if plan["should_charge_now"] and self._locked_plan is None and not is_waiting_for_prices:
                self._locked_plan = plan.copy()
                self._locked_plan_soc = self._virtual_soc
                _LOGGER.info(
                    "🔒 Locking charging plan at %.1f%% SoC (plan will remain stable until SoC updates)",
                    self._locked_plan_soc
                )
            
            # Auto-generate plan image when car is plugged and plan is ready
            if data.get("car_plugged", False):
                await self._auto_generate_plan_image_if_needed(plan, is_locked=False)

        # Handle Buffer Logic (stateful, so stays in coordinator)
        # Update scheduled end when we're waiting to charge
        if not plan["should_charge_now"] and plan.get("session_end_time"):
            self._last_scheduled_end = datetime.fromisoformat(
                plan["session_end_time"]
            )
        
        # Clear scheduled end when charging starts (otherwise it blocks future charges)
        if plan["should_charge_now"] and self._last_scheduled_end:
            _LOGGER.debug(
                "📍 Clearing scheduled_end %s because charging is now active",
                self._last_scheduled_end.strftime("%H:%M:%S")
            )
            self._last_scheduled_end = None

        # Buffer logic: keep charging for 15min after scheduled end
        if not plan["should_charge_now"] and self._last_scheduled_end:
            now_dt = datetime.now()
            buffer_end = self._last_scheduled_end + timedelta(minutes=15)
            if self._last_scheduled_end <= now_dt < buffer_end:
                _LOGGER.warning(
                    "🚨 Buffer Logic Override: Forcing charge because current time %s is "
                    "within 15min buffer after last_scheduled_end %s",
                    now_dt.strftime("%H:%M:%S"),
                    self._last_scheduled_end.strftime("%H:%M:%S")
                )
                plan["should_charge_now"] = True
                plan["charging_summary"] = "Charging Buffer Active."
            elif now_dt >= buffer_end:
                # Clear old scheduled end if we're past the buffer
                _LOGGER.debug(
                    "📍 Clearing old scheduled_end %s (now %s, buffer expired)",
                    self._last_scheduled_end.strftime("%H:%M:%S"),
                    now_dt.strftime("%H:%M:%S")
                )
                self._last_scheduled_end = None
        return plan

    async def _manage_car_refresh(self, data: dict, plan: dict):
        if not data.get("car_plugged"):
            return

        svc = self.conf_keys.get("refresh_svc")
        # Use shared entity
        ent = self.conf_keys.get("car_target_ent")
        interval_mode = self.conf_keys.get("refresh_int", REFRESH_NEVER)

        if not svc or not ent or interval_mode == REFRESH_NEVER:
            return
        
        # CRITICAL: Force refresh when first entering maintenance mode to get accurate final SoC
        # This prevents graph dips from stale sensor values
        maintenance_now = "Maintenance mode active" in plan.get("charging_summary", "")
        if maintenance_now and self._last_applied_state == "charging":
            _LOGGER.debug("📊 Entering maintenance mode - triggering immediate refresh for final SoC")
            await self._trigger_car_refresh(svc, ent, trigger_learning=False)
            return

        now = datetime.now()

        if self._last_car_refresh_time:
            delta = now - self._last_car_refresh_time
        else:
            delta = timedelta(days=365)

        should_refresh = False

        if interval_mode == REFRESH_30_MIN and delta > timedelta(minutes=30):
            should_refresh = True
        elif interval_mode == REFRESH_1_HOUR and delta > timedelta(hours=1):
            should_refresh = True
        elif interval_mode == REFRESH_2_HOURS and delta > timedelta(hours=2):
            should_refresh = True
        elif interval_mode == REFRESH_3_HOURS and delta > timedelta(hours=3):
            should_refresh = True
        elif interval_mode == REFRESH_4_HOURS and delta > timedelta(hours=4):
            should_refresh = True
        elif interval_mode == REFRESH_AT_TARGET:
            # Smart refresh mode with learning
            should_refresh, trigger_learning = self._should_trigger_smart_refresh(plan, delta)
            if should_refresh:
                await self._trigger_car_refresh(svc, ent, trigger_learning=trigger_learning)
            return

        if should_refresh:
            await self._trigger_car_refresh(svc, ent, trigger_learning=False)

    def _should_trigger_smart_refresh(self, plan: dict, time_since_last: timedelta) -> tuple[bool, bool]:
        """Determine if smart refresh should be triggered for efficiency learning.
        
        Returns:
            tuple[bool, bool]: (should_refresh, trigger_learning)
        """
        # Only for smart refresh mode
        if not self.session_manager.current_session:
            return (False, False)  # Not charging
        
        planned_end = plan.get("session_end_time")
        if not planned_end:
            # Fallback: refresh if at target and time has passed (but no learning)
            if self._virtual_soc >= float(plan.get("planned_target_soc", 80)):
                if time_since_last > timedelta(hours=12):
                    return (True, False)  # Refresh but no learning
            return (False, False)
        
        # Parse session_end_time if it's a string
        if isinstance(planned_end, str):
            try:
                planned_end = datetime.fromisoformat(planned_end)
            except Exception:
                return (False, False)
        
        now = datetime.now()
        session_start_str = self.session_manager.current_session.get("start_time")
        if session_start_str:
            session_start = datetime.fromisoformat(session_start_str) if isinstance(session_start_str, str) else session_start_str
            session_duration_minutes = (planned_end - session_start).total_seconds() / 60
        else:
            session_duration_minutes = 0
        
        time_to_end_minutes = (planned_end - now).total_seconds() / 60
        
        # Don't refresh if session hasn't started or already ended
        if time_to_end_minutes < 0 or time_to_end_minutes > 300:  # More than 5 hours
            return (False, False)
        
        # Only do learning if session is at least 60 minutes
        if session_duration_minutes < 60:
            _LOGGER.debug("📊 Skipping learning: session too short (%.0f min)", session_duration_minutes)
            # Still refresh at target if needed, but no learning
            if self._virtual_soc >= float(plan.get("planned_target_soc", 80)):
                if time_since_last > timedelta(hours=1):
                    return (True, False)
            return (False, False)
        
        sessions = self.learning_state.get(LEARNING_SESSIONS, 0)
        locked = self.learning_state.get(LEARNING_LOCKED, False)
        last_refresh_str = self.learning_state.get(LEARNING_LAST_REFRESH)
        
        # Convert last_refresh from ISO string if needed
        last_refresh = None
        if last_refresh_str:
            if isinstance(last_refresh_str, str):
                try:
                    last_refresh = datetime.fromisoformat(last_refresh_str)
                except ValueError:
                    _LOGGER.error(
                        "Could not parse stored last_refresh %r; treating the "
                        "plan as stale", last_refresh_str,
                    )
            elif isinstance(last_refresh_str, datetime):
                last_refresh = last_refresh_str
        
        minutes_since_last = 999
        if last_refresh:
            minutes_since_last = (now - last_refresh).total_seconds() / 60
        
        if locked or sessions >= 10:
            # Locked phase: single refresh 30min before completion for verification
            if 25 < time_to_end_minutes <= 35 and minutes_since_last > 30:
                _LOGGER.debug("📊 Locked: Refresh 30min before end for verification")
                return (True, True)  # Refresh WITH learning
        else:
            # Learning phase: refresh 30min before end WITH learning
            if 25 < time_to_end_minutes <= 35 and minutes_since_last > 30:
                _LOGGER.debug("📊 Learning: Refresh 30min before end")
                return (True, True)  # Refresh WITH learning
        
        # If we're at target SoC and haven't refreshed recently, do it (but no learning)
        if self._virtual_soc >= float(plan.get("planned_target_soc", 80)):
            if time_since_last > timedelta(hours=1):
                _LOGGER.debug("📊 Target reached: Refresh for confirmation (no learning)")
                return (True, False)  # Refresh but NO learning
        
        return (False, False)

    async def _trigger_car_refresh(self, service: str, entity_id: str, trigger_learning: bool = False):
        try:
            # Record the estimate at every refresh, not only the learning ones.
            # _update_virtual_soc compares the incoming reading against this to
            # decide whether the refresh actually produced a new value, and a
            # baseline left over from some earlier refresh made that verdict
            # arbitrary.
            self._soc_before_refresh = self._virtual_soc
            self._sensor_soc_at_refresh = self._last_sensor_soc
            if trigger_learning:
                self._add_log(f"Forcing Car Refresh for Learning (Virtual SoC: {self._virtual_soc:.1f}%)")
            else:
                self._add_log(f"Forcing Car Refresh (Virtual SoC: {self._virtual_soc:.1f}%)")
            
            domain, name = service.split(".", 1)

            payload = {}
            if "." in entity_id:
                payload["entity_id"] = entity_id
            else:
                payload["device_id"] = entity_id

            await self.hass.services.async_call(domain, name, payload, blocking=True)
            refresh_time = datetime.now()
            self._last_car_refresh_time = refresh_time
            self._refresh_trigger_timestamp = refresh_time
            
            # A forced refresh no longer schedules its own evaluation. Its job
            # is to produce a fresh reading; the measurement is taken when that
            # reading lands, in _update_virtual_soc, where the interval it
            # covers is actually known.
            if trigger_learning:
                interval_mode = self.conf_keys.get("refresh_int", REFRESH_NEVER)
                if interval_mode == REFRESH_AT_TARGET and self.session_manager.current_session:
                    self.learning_state[LEARNING_LAST_REFRESH] = refresh_time.isoformat()
        except Exception as e:
            # A failed attempt counts against the interval exactly like a
            # successful one. Otherwise the throttle never engages and every
            # coordinator tick (the P1 meter alone ticks every 10 s) retries
            # the car's cloud API, which got a Hyundai account logged out for
            # "unusual activity" (code 9035). The learning timestamps stay
            # untouched: no fresh reading is on its way.
            self._last_car_refresh_time = datetime.now()
            _LOGGER.error(f"Failed to force refresh car: {e}")

    def _reset_learning_window(self):
        """Drop the open measurement window without taking a measurement."""
        self._anchor_sensor_soc = None
        self._anchor_time = None
        self._anchor_loss_used = None
        self._anchor_suspect = False

    def _read_energy_meter(self) -> float | None:
        """Current reading of the configured cumulative energy meter, in kWh."""
        entity_id = self.conf_keys.get("charger_energy")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = str((state.attributes or {}).get("unit_of_measurement", "")).strip()
        if unit.upper() == "WH":
            value /= 1000.0
        return value

    def _read_energy_meter_baseline(self):
        """Re-baseline the energy meter without booking the delta.

        Called while not charging, so that energy metered during a pause — or
        by some other consumer sharing the meter — is not attributed to the car
        the moment charging resumes.
        """
        reading = self._read_energy_meter()
        if reading is not None:
            self._last_energy_reading = reading

    def _read_charger_power_kw(self, data: dict) -> float | None:
        """Instantaneous charger power in kW, from the best available source."""
        entity_id = self.conf_keys.get("charger_power")
        if entity_id:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                try:
                    value = float(state.state)
                except (TypeError, ValueError):
                    value = None
                if value is not None:
                    unit = str((state.attributes or {}).get("unit_of_measurement", ""))
                    return value / 1000.0 if unit.upper().startswith("W") else value

        phases = [data.get("ch_l1", 0.0), data.get("ch_l2", 0.0), data.get("ch_l3", 0.0)]
        total_amps = sum(a for a in phases if a and a > 0)
        if total_amps > 0:
            # Summed, not 3 x the largest: correct for single-phase chargers too.
            return (NOMINAL_VOLTAGE * total_amps) / 1000.0

        return None

    def _reset_session_savings(self):
        """Forget the previous session's figure so the next one starts clean."""
        self.session_savings = None
        self.session_savings_planned = None
        self.session_savings_baseline = None
        self._session_savings_kwh = 0.0

    def _track_session_savings(self, data: dict):
        """Hold what the scheduling bought for this session.

        The planner answers a narrower question every tick: for the energy
        *still* to be pulled, what does the chosen schedule cost against taking
        slots as they come from now. Once charging starts, that energy shrinks
        towards zero and so does the saving, which made the sensor read as if
        the benefit were evaporating while the session was in fact collecting
        it. So the figure is latched for the size of job the plan describes, and
        only re-latched when the job actually grows — a raised target, or a
        fresh plan after the car reported a lower SoC than the estimator
        assumed. Delivery shrinking the remainder is not a change of plan.
        """
        savings = data.get("estimated_savings")
        if savings is None:
            return

        kwh = data.get("planned_grid_kwh") or 0.0
        # A hair of tolerance: re-planning the same job can jitter the figure by
        # a fraction of a kWh without the job having changed.
        grew = kwh > self._session_savings_kwh + 0.05

        if self.session_savings is None or grew:
            self.session_savings = savings
            self.session_savings_planned = data.get("planned_cost")
            self.session_savings_baseline = data.get("baseline_cost")
            self._session_savings_kwh = kwh

    def _measure_energy_delta(self, data: dict, hours: float) -> tuple[float, str]:
        """Energy delivered since the previous update, in kWh.

        Walks MEASUREMENT_SOURCES from most to least trustworthy. The bottom
        rung — integrating the current we *commanded* — is what this integration
        always did, and it is the one that drifts: if the car stops accepting
        charge, nothing measures that, and the estimate keeps climbing. Any of
        the rungs above it makes that impossible, so this is worth configuring.
        """
        meter = self._read_energy_meter()
        if meter is not None:
            previous = self._last_energy_reading
            self._last_energy_reading = meter
            if previous is not None:
                delta = meter - previous
                if delta < 0:
                    # The meter reset (integration reload, device reboot). One
                    # interval of energy is lost; inventing a value from a
                    # cumulative counter that just went backwards would be worse.
                    _LOGGER.info(
                        "Charger energy meter went backwards (%.3f -> %.3f kWh); "
                        "treating this interval as zero and re-baselining",
                        previous, meter,
                    )
                    return 0.0, "energy"
                return delta, "energy"
            # First reading only establishes the baseline.
            return 0.0, "energy"

        power_kw = self._read_charger_power_kw(data)
        if power_kw is not None:
            source = "power" if self.conf_keys.get("charger_power") else "current"
            return power_kw * hours, source

        # Last resort: assume the commanded current was actually delivered.
        if self._last_applied_amps and self._last_applied_amps > 0:
            commanded_kw = (3 * NOMINAL_VOLTAGE * self._last_applied_amps) / 1000.0
            return commanded_kw * hours, "commanded"

        return 0.0, "none"

    def _observe_charge_power(self, data: dict):
        """Learn how much power this setup actually delivers while charging.

        The planner sizes a session from the house fuse, which is optimistic in
        two ways: the car's onboard charger is usually the lower limit, and load
        balancing throttles the charger whenever the house draws. Neither is
        repaid elsewhere — overload compensation only accrues while charging is
        fully paused under the 6 A cutoff, never while it is merely throttled —
        so a plan sized on the fuse comes up short.

        Averaging what actually flowed folds both effects in at once, without
        needing to model either.

        Sources, best first, so a setup missing any of them still works:
          1. a configured charger power sensor,
          2. the per-phase current sensors, summed (correct for one or three
             phases alike, unlike a fixed 3x multiplier),
          3. nothing — the planner keeps using its fuse-derived estimate.
        """
        if self._last_applied_state != "charging":
            return

        observed_kw = None

        power_entity = self.conf_keys.get("charger_power")
        if power_entity:
            state = self.hass.states.get(power_entity)
            if state is not None and state.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                try:
                    value = float(state.state)
                except (TypeError, ValueError):
                    value = None
                if value is not None:
                    unit = (state.attributes or {}).get("unit_of_measurement", "")
                    observed_kw = value / 1000.0 if str(unit).upper().startswith("W") else value

        if observed_kw is None:
            phases = [data.get("ch_l1", 0.0), data.get("ch_l2", 0.0), data.get("ch_l3", 0.0)]
            total_amps = sum(a for a in phases if a and a > 0)
            if total_amps > 0:
                observed_kw = (NOMINAL_VOLTAGE * total_amps) / 1000.0

        if observed_kw is None or observed_kw < MIN_POWER_SAMPLE_KW:
            return
        if not (MIN_OBSERVED_POWER_KW <= observed_kw <= MAX_OBSERVED_POWER_KW):
            _LOGGER.debug(
                "Ignoring implausible charge power sample: %.2f kW", observed_kw
            )
            return

        samples = self.learning_state.get(LEARNING_POWER_SAMPLES, 0)
        current = self.learning_state.get(LEARNING_CHARGE_POWER)

        if not current or samples == 0:
            new_value = observed_kw
        else:
            # Slow EMA: this should track the setup's typical behaviour, not
            # follow every dip while the kettle is on.
            new_value = current + 0.05 * (observed_kw - current)

        self.learning_state[LEARNING_CHARGE_POWER] = new_value
        self.learning_state[LEARNING_POWER_SAMPLES] = samples + 1

        if (samples + 1) % 60 == 0:
            self._save_data()

    def _open_learning_window(self, sensor_soc: float, when: datetime):
        """Anchor a new measurement window at a real sensor reading."""
        self._anchor_sensor_soc = sensor_soc
        self._anchor_time = when
        self._anchor_loss_used, _ = get_effective_charger_loss(
            self.config_settings, self.learning_state
        )
        self._anchor_suspect = False

    def _close_learning_window(self, sensor_soc: float, when: datetime):
        """Compare the model's prediction against the car's own answer.

        Both ends of the window are real reported readings, so the car's
        reporting lag cancels out and no assumption about when the reading was
        taken is needed. `self._virtual_soc` still holds the prediction for
        this instant — the caller snaps it to the sensor immediately after.
        """
        if self._anchor_sensor_soc is None or self._anchor_loss_used is None:
            return

        predicted_gain = self._virtual_soc - self._anchor_sensor_soc
        observed_gain = sensor_soc - self._anchor_sensor_soc

        if self._anchor_suspect:
            _LOGGER.debug(
                "📊 Discarding measurement window: it contains unmeasured or "
                "clamped charge (predicted %.1f%%, observed %.1f%%)",
                predicted_gain, observed_gain,
            )
            return

        if predicted_gain < MIN_LEARNING_WINDOW_SOC:
            _LOGGER.debug(
                "📊 Skipping measurement: window too small (%.1f%% predicted, "
                "need %.1f%%)", predicted_gain, MIN_LEARNING_WINDOW_SOC,
            )
            return

        if observed_gain < 0:
            # The car was driven, or the BMS recalibrated downward. Either way
            # this window did not measure charging.
            _LOGGER.debug(
                "📊 Skipping measurement: SoC fell %.1f%% during the window",
                observed_gain,
            )
            return

        self._apply_efficiency_measurement(
            predicted_gain=predicted_gain,
            observed_gain=observed_gain,
            loss_used=self._anchor_loss_used,
            when=when,
        )

    def _apply_efficiency_measurement(
        self,
        predicted_gain: float,
        observed_gain: float,
        loss_used: float,
        when: datetime,
    ):
        """Fold one measurement into the learned loss.

        The estimator adds `raw_gain * (1 - loss/100)` per cycle, so over a
        window `predicted = raw * (1 - loss_used/100)` while the truth is
        `observed = raw * (1 - loss_true/100)`. Eliminating the unobservable
        raw gain gives a closed-form estimate of the real loss:

            loss_true = 100 * (1 - (observed / predicted) * (1 - loss_used/100))

        That single-shot estimate is noisy, so it is blended into the running
        value with a step that shrinks as confidence grows, rather than nudged
        by a fixed ladder.
        """
        efficiency_used = 1.0 - (loss_used / 100.0)
        implied_loss = 100.0 * (1.0 - (observed_gain / predicted_gain) * efficiency_used)
        implied_loss = max(MIN_LEARNED_LOSS, min(MAX_LEARNED_LOSS, implied_loss))

        measurements = self.learning_state.get(LEARNING_MEASUREMENTS, 0)
        confidence = self.learning_state.get(LEARNING_CONFIDENCE, 0)
        current_loss = self.learning_state.get(LEARNING_CHARGER_LOSS, loss_used)

        residual = implied_loss - current_loss

        # Move fast while the estimate is still unformed, slowly once it is.
        alpha = 0.5 if measurements < 5 else (0.3 if confidence < 6 else 0.15)
        new_loss = current_loss + alpha * residual
        new_loss = max(MIN_LEARNED_LOSS, min(MAX_LEARNED_LOSS, new_loss))

        # Margin tightens as the estimate settles.
        if confidence < 3:
            margin = 3.0
        elif confidence < 6:
            margin = 2.0
        else:
            margin = 1.0

        if abs(residual) <= margin:
            confidence += 1
            reason = f"Within {margin:.1f}% margin, confidence increased"
        elif residual > 0:
            confidence = max(0, confidence - 1)
            reason = f"Under-delivering: implied loss {implied_loss:.1f}%, raising estimate"
        else:
            confidence = max(0, confidence - 1)
            reason = f"Over-delivering: implied loss {implied_loss:.1f}%, lowering estimate"

        confidence = min(10, confidence)
        measurements += 1
        locked = confidence >= 8
        if locked and not self.learning_state.get(LEARNING_LOCKED, False):
            reason += " - LOCKED IN"

        self.learning_state.update({
            LEARNING_CHARGER_LOSS: new_loss,
            LEARNING_CONFIDENCE: confidence,
            LEARNING_MEASUREMENTS: measurements,
            LEARNING_LOCKED: locked,
            LEARNING_MODEL_VERSION: CURRENT_LEARNING_MODEL,
        })

        history = self.learning_state.get(LEARNING_HISTORY, [])
        history.append({
            "timestamp": when.isoformat(),
            "predicted_gain": round(predicted_gain, 2),
            "observed_gain": round(observed_gain, 2),
            "loss_used_pct": round(loss_used, 1),
            "implied_loss_pct": round(implied_loss, 1),
            "new_loss_pct": round(new_loss, 1),
            "confidence": confidence,
        })
        self.learning_state[LEARNING_HISTORY] = history[-10:]

        self._add_log(
            f"Efficiency Learning: {reason}. "
            f"Loss now {new_loss:.1f}% (confidence {confidence}/10). "
            f"Predicted +{predicted_gain:.1f}%, measured +{observed_gain:.1f}%"
        )

        _LOGGER.info(
            "🎓 Learning: predicted +%.2f%% vs measured +%.2f%% over the window "
            "(ran at %.1f%% loss) → implied %.1f%%, blended to %.1f%% "
            "(confidence %d/10, measurements %d, locked=%s) - %s",
            predicted_gain, observed_gain, loss_used, implied_loss,
            new_loss, confidence, measurements, locked, reason,
        )

        self._save_data()

    def _update_locked_plan_status(self, locked_plan: dict) -> dict:
        """Update should_charge_now in locked plan based on current time and schedule.
        
        This allows the locked plan to continue executing its charging schedule
        without recalculating the entire plan.
        """
        now = datetime.now()
        schedule = locked_plan.get("charging_schedule", [])
        
        # Check if current time is within any active charging slot
        should_charge = False
        for slot in schedule:
            if not slot.get("active", False):
                continue
            slot_start = datetime.fromisoformat(slot["start"])
            slot_end = datetime.fromisoformat(slot["end"])
            if slot_start <= now < slot_end:
                should_charge = True
                break
        
        locked_plan["should_charge_now"] = should_charge
        return locked_plan

    def _check_car_limit_drift(self):
        """Warn when the car's reported charge limit disagrees with the one
        we believe we applied.

        Setting the limit is fire-and-forget: a successful service call only
        means Home Assistant accepted it, not that the car did. The virtual
        SoC clamp uses _last_applied_car_limit, so a silent disagreement lets
        the estimate run above the car's real ceiling.
        """
        entity_id = self.conf_keys.get("car_limit")
        if not entity_id or self._last_applied_car_limit <= 0:
            # Nothing applied, or it was reset when charging paused. Forget
            # any earlier mismatch, otherwise the stale flag suppresses the
            # next real one (this check only logs on transitions).
            self._car_limit_drift_logged = False
            self.car_limit_drift_active = False
            return

        # The car only reports its limit when it next phones home. Measured
        # at ~41 minutes in practice, so a fresh disagreement means nothing
        # — it is the ones that persist past that which matter.
        if self._car_limit_write_time is None:
            return
        if datetime.now() - self._car_limit_write_time < CAR_LIMIT_GRACE:
            return
        state_obj = self.hass.states.get(entity_id)
        if state_obj is None or state_obj.state in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
            return
        try:
            actual = float(state_obj.state)
        except (TypeError, ValueError):
            return

        drifted = abs(actual - self._last_applied_car_limit) > 0.5
        self.car_limit_reported = actual
        self.car_limit_drift_active = drifted
        if drifted == self._car_limit_drift_logged:
            return  # only log the transitions, not every cycle
        self._car_limit_drift_logged = drifted
        if drifted:
            _LOGGER.error(
                "Car charge limit mismatch: we applied %s%% %s ago but %s "
                "still reports %s%%. The virtual SoC clamp uses the applied "
                "value, so the estimate may run above the car's real limit.",
                self._last_applied_car_limit,
                datetime.now() - self._car_limit_write_time,
                entity_id, actual,
            )
        else:
            _LOGGER.info(
                "Car charge limit now agrees with %s at %s%%", entity_id, actual
            )

    def _update_virtual_soc(self, data: dict):
        current_time = datetime.now()
        sensor_soc = data.get("car_soc")

        # Validate the underlying HA state so we don't treat unavailable/unknown as a real 0.0
        # (our _fetch_sensor_data() uses 0.0 as a fallback for invalid states).
        sensor_state_valid = True
        car_soc_entity = self.conf_keys.get("car_soc")
        if car_soc_entity:
            state_obj = self.hass.states.get(car_soc_entity)
            if state_obj is None or state_obj.state in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                sensor_state_valid = False

        # Did the forced refresh actually produce a new reading? That is a
        # question about the sensor, so compare against what the sensor said
        # when the refresh went out — comparing against the *estimate* at that
        # moment conflated "the car reported something new" with "the car
        # disagrees with us", and answered wrongly in both directions.
        trust_sensor_period = False
        if self._refresh_trigger_timestamp:
            if (current_time - self._refresh_trigger_timestamp) < timedelta(minutes=5):
                if (
                    sensor_soc is not None
                    and self._sensor_soc_at_refresh is not None
                    and abs(float(sensor_soc) - self._sensor_soc_at_refresh) > 0.05
                ):
                    trust_sensor_period = True

        sensor_soc_f = None
        if sensor_state_valid and sensor_soc is not None:
            try:
                sensor_soc_f = float(sensor_soc)
            except (TypeError, ValueError):
                sensor_soc_f = None

        # Treat both "charging" and "maintenance" as actively connected (car plugged in)
        # Don't trust stale downward sensor movements in either state
        actively_charging = self._last_applied_state in ("charging", "maintenance")
        
        # Check if sensor value actually changed (indicating a real update from the car)
        sensor_value_changed = (
            sensor_soc_f is not None 
            and self._last_sensor_soc is not None 
            and abs(sensor_soc_f - self._last_sensor_soc) > 0.1  # More than 0.1% difference
        )
        
        if sensor_soc_f is not None:
            # During active charging/maintenance: only trust sensor when:
            # 1. It's a forced refresh window, OR
            # 2. The sensor value actually changed (real update from car), OR
            # 3. Virtual SoC is uninitialized
            # This prevents wobbling from re-reading the same stale sensor value
            if actively_charging:
                if trust_sensor_period or sensor_value_changed or self._virtual_soc == 0.0:
                    # A fresh reading closes the current measurement window: the
                    # model's prediction and the car's own answer now describe
                    # the same interval, so this is the one moment where the two
                    # can be compared without guessing at the reporting lag.
                    if sensor_value_changed:
                        self._close_learning_window(sensor_soc_f, current_time)
                    self._virtual_soc = sensor_soc_f
                    self._open_learning_window(sensor_soc_f, current_time)
                    _LOGGER.debug(
                        f"Virtual SoC updated to {sensor_soc_f:.1f}% while plugged in "
                        f"(forced_refresh={trust_sensor_period}, value_changed={sensor_value_changed})"
                    )
                # else: ignore unchanged sensor value while plugged in; rely purely on virtual estimator
            else:
                # When not charging the sensor is always the better source: the
                # car may have been driven or charged elsewhere. Follow it in
                # both directions, and start a fresh window — energy that did
                # not come through this charger tells us nothing about it.
                self._virtual_soc = sensor_soc_f
                self._open_learning_window(sensor_soc_f, current_time)

            # Update last sensor value for next comparison
            self._last_sensor_soc = sensor_soc_f

        if self._last_applied_state in ("charging", "assist"):
            seconds_passed = (current_time - self._last_update_time).total_seconds()
            hours_passed = max(0.0, seconds_passed / 3600.0)

            grid_kwh, source = self._measure_energy_delta(data, hours_passed)
            data["energy_source"] = source
            self.energy_source = source

            ch_l1 = data.get("ch_l1", 0.0)
            ch_l2 = data.get("ch_l2", 0.0)
            ch_l3 = data.get("ch_l3", 0.0)

            # Only the bottom rung of the chain can invent energy that never
            # flowed. Watch it the same way as before; the rungs above it
            # measure reality and cannot drift this way.
            if source == "commanded":
                # Energy we believe flowed but did not measure must not teach
                # the model anything.
                self._anchor_suspect = True
                if self._amps_fallback_since is None:
                    self._amps_fallback_since = current_time
                elif (
                    not self._amps_fallback_logged
                    and current_time - self._amps_fallback_since > timedelta(minutes=5)
                ):
                    self._amps_fallback_logged = True
                    self.charge_estimate_drift_active = True
                    _LOGGER.error(
                        "No measured charger output for over 5 minutes while %sA "
                        "was commanded; the virtual SoC is still being advanced "
                        "from the commanded value and may now be too high. "
                        "Measured phases: %.2f/%.2f/%.2f A. Configuring a charger "
                        "energy or power sensor would remove this guesswork.",
                        self._last_applied_amps, ch_l1, ch_l2, ch_l3,
                    )
            else:
                self._amps_fallback_since = None
                self._amps_fallback_logged = False
                self.charge_estimate_drift_active = False

            if grid_kwh > 0:
                # The estimator and the planner must run on the same efficiency
                # figure. They used to disagree — this read the raw value from
                # entry.data, ignoring both the options flow and everything
                # learning had derived — which left the learning loop adjusting
                # a number that never fed the quantity it was measuring.
                efficiency_pct, _ = get_effective_charger_loss(
                    self.config_settings, self.learning_state
                )
                efficiency_factor = 1.0 - (efficiency_pct / 100.0)
                added_kwh = grid_kwh * efficiency_factor
                self.session_manager.add_grid_energy(grid_kwh, data)

                if self.car_capacity > 0:
                    added_percent = (added_kwh / self.car_capacity) * 100.0
                    self._virtual_soc += added_percent
                    # A clamp truncates the prediction, so the window would look
                    # like an over-prediction that never happened.
                    if self._last_applied_car_limit > 0:
                        if self._virtual_soc > self._last_applied_car_limit:
                            self._virtual_soc = float(self._last_applied_car_limit)
                            self._anchor_suspect = True
                    if self._virtual_soc > 100.0:
                        self._virtual_soc = 100.0
                        self._anchor_suspect = True
        else:
            # Keep the meter baseline current while paused, so resuming does not
            # book the idle gap as a single huge delivery.
            self._read_energy_meter_baseline()

        self._last_update_time = current_time
        return trust_sensor_period

    def _car_is_requesting(self, status: str | None) -> bool:
        if not status:
            return False
        return status in CHARGER_REQUEST_STATES or "request" in status

    def _car_is_drawing(self, status: str | None) -> bool:
        if not status:
            return False
        return status in CHARGER_ACTIVE_STATES or "charging" in status

    def _evaluate_idle_assist(self, data: dict, plan: dict, should_charge: bool,
                              safe_amps: int) -> bool:
        """Decide whether to grant current to a car that is asking for it.

        Holding the limiter at 0 A is right while the plan still owes the car
        energy — the session stays suspended and resumes in seconds. It is wrong
        once the plan is done: the hold persists for hours, and a car that then
        asks for a session (to run cabin preconditioning off the grid rather
        than off the pack) is refused and waits indefinitely. Granting for as
        long as it keeps asking hands the decision back to the car, which ends
        the session at its own charge limit.

        Returns True while an assist should be active. Every gate below is a
        reason the answer is no.
        """
        if not self.config_settings.get("idle_request_assist"):
            return self._end_idle_assist(None)
        if not self.conf_keys.get("charger_status"):
            return self._end_idle_assist(None)
        if not data.get("car_plugged", False):
            return self._end_idle_assist("car unplugged")
        if should_charge:
            # The plan is driving; assist has nothing to add.
            return self._end_idle_assist("plan resumed charging")

        status = data.get("charger_status")
        target_soc = float(plan.get("planned_target_soc", 0) or 0)
        soc = float(data.get("car_soc", 0) or 0)

        # Only once the plan has nothing left to deliver. Below target we are
        # deliberately waiting for a cheaper hour, and that must still win.
        if target_soc and soc + 0.5 < target_soc:
            return self._end_idle_assist(None)

        # Never buy more than the plan asked for. The car normally stops itself
        # at its own charge limit; this is the backstop for a car limit that
        # sits above the target.
        if target_soc and soc > target_soc + IDLE_ASSIST_SOC_OVERSHOOT:
            return self._end_idle_assist("target exceeded")

        # Load balancing still outranks this. Below the 6 A floor there is
        # nothing to grant.
        if safe_amps < 6:
            return self._end_idle_assist("house load leaves no headroom")

        now = datetime.now()
        if self._idle_assist_active:
            # Bill the time actually spent assisting, then check the budget.
            if self._idle_assist_last_tick:
                elapsed = (now - self._idle_assist_last_tick).total_seconds() / 60.0
                self._idle_assist_minutes += max(0.0, elapsed)
            self._idle_assist_last_tick = now

            budget = self.config_settings.get(
                "idle_assist_max_minutes", DEFAULT_IDLE_ASSIST_MAX_MINUTES
            )
            if self._idle_assist_minutes >= budget:
                return self._end_idle_assist(f"{budget:.0f} min budget spent")

            # Hold the grant across requesting -> charging. Cutting it the
            # moment the car starts drawing is the failure this fixes.
            if self._car_is_requesting(status) or self._car_is_drawing(status):
                return True
            return self._end_idle_assist(f"car stopped asking ({status})")

        if not self._car_is_requesting(status):
            return False

        self._idle_assist_active = True
        self._idle_assist_last_tick = now
        self._add_log(
            f"Idle assist: car is asking for a session at {soc:.0f}% — granting current"
        )
        return True

    def _end_idle_assist(self, reason: str | None) -> bool:
        """Clear an active assist, logging why. Always returns False."""
        if self._idle_assist_active:
            self._idle_assist_active = False
            self._idle_assist_last_tick = None
            if reason:
                self._add_log(f"Idle assist ended: {reason}")
        return False

    def _reset_lost_time(self):
        """Forget lost charging time: a new cable is a new session."""
        self._lost_minutes = 0.0
        self._session_lost_minutes = 0.0
        self._session_behind = False
        self._lost_time_last_tick = None
        self._lost_time_day = None
        self._delivered_kwh_since_report = 0.0
        self._delivery_report_soc = None
        self._catch_up_active = False
        self._headroom_since = None
        self._declined_since = None

    def _estimated_soc(self) -> float:
        """Best guess at the SoC now, for deciding what is left to charge.

        While paused the virtual SoC follows the car's last report, which can
        be hours old, so energy delivered before the pause goes missing. Adding
        the measured delivery since that report puts it back. Never lower than
        the virtual SoC.
        """
        if self._delivery_report_soc is None or self.car_capacity <= 0:
            return self._virtual_soc
        loss, _ = get_effective_charger_loss(self.config_settings, self.learning_state)
        gained = (
            self._delivered_kwh_since_report * (1.0 - loss / 100.0)
            / self.car_capacity * 100.0
        )
        return min(100.0, max(self._virtual_soc, self._delivery_report_soc + gained))

    def _planning_data(self, data: dict) -> dict:
        """Inputs for the planner, with the SoC estimate once a session is behind.

        Held just below the target: an estimate may shrink the plan, but only
        the car's own report may declare it finished.
        """
        if not self._session_behind:
            return data
        soc = self._estimated_soc()
        if self._locked_plan_target:
            soc = min(soc, self._locked_plan_target - 1.0)
        return {**data, "car_soc": max(soc, self._virtual_soc)}

    def _car_declines(self, data: dict) -> bool:
        """Current is on offer, but the car neither draws it nor asks for it."""
        if self._last_applied_state != "charging" or self._last_applied_amps <= 0:
            return False
        power = self._read_charger_power_kw(data)
        return (
            power is not None
            and power < MIN_POWER_SAMPLE_KW
            and not self._car_is_requesting(data.get("charger_status"))
        )

    def _apply_catch_up(self, data: dict, plan: dict):
        """Charge outside the plan when the session is behind and there is room.

        The plan is made from prices alone and cannot know when the house will
        leave room. On 2026-12-13 the charger was blocked in most of its planned
        quarters, while 9-17 A stood free for over an hour in between, at
        practically the same price, and the car left at 64 % instead of 80 %.

        Only turns the plan's decision on. Load balancing, the safety cutoff and
        the car limit apply to a catch-up exactly as to a planned slot.
        """
        now = datetime.now()
        headroom = math.floor(data.get("max_available_current", 0)) >= MIN_CHARGE_AMPS
        if not headroom:
            self._headroom_since = None
        elif self._headroom_since is None:
            self._headroom_since = now

        declined = False
        if self._car_declines(data):
            if self._declined_since is None:
                self._declined_since = now
            declined = (
                now - self._declined_since
            ).total_seconds() >= CATCH_UP_DECLINED_SECONDS
        else:
            self._declined_since = None
        departure_day = str(plan.get("plan_departure_time") or "")[:10]
        new_departure = bool(
            departure_day and self._lost_time_day and departure_day != self._lost_time_day
        )
        self._lost_time_day = departure_day or self._lost_time_day
        if declined or new_departure:
            # Full, or left plugged in past its departure: nothing to catch up.
            self._session_behind = False
            self._session_lost_minutes = 0.0
            self._lost_minutes = 0.0

        target = float(plan.get("planned_target_soc", 0) or 0)
        status_known = (
            not self.conf_keys.get("charger_status")
            or data.get("charger_status") is not None
        )
        wanted = (
            self.config_settings.get("catch_up_price_percent", 0) > 0
            and self._session_behind
            and data.get("car_plugged", False)
            and not plan.get("should_charge_now")
            # An unreachable charger would only be sent failing commands.
            and status_known
            and self._estimated_soc() < target
            and "Maintenance mode active" not in plan.get("charging_summary", "")
            and catch_up_price_ok(
                plan.get("charging_schedule") or [],
                now,
                self.config_settings["catch_up_price_percent"],
                data.get(ENTITY_PRICE_EXTRA_FEE, 0.0) or 0.0,
                data.get(ENTITY_PRICE_VAT, 0.0) or 0.0,
            )
        )
        in_hold = self._safety_hold_until is not None and now < self._safety_hold_until
        if wanted and self._catch_up_active:
            # Ride out a single low reading; the cutoff decides when to stop.
            active = not in_hold
        else:
            active = (
                wanted
                and not in_hold
                and headroom
                and (now - self._headroom_since).total_seconds()
                >= CATCH_UP_HEADROOM_SECONDS
            )

        if active and not self._catch_up_active:
            self._add_log(
                f"Catching up: {self._session_lost_minutes:.0f} min lost to house "
                "load, and there is room now at close to the planned price"
            )
        elif self._catch_up_active and not active:
            self._add_log("Catch-up ended")
            # What was delivered may have made the dearest slots unnecessary.
            self._locked_plan = None
            self._locked_plan_soc = None
        self._catch_up_active = active
        if active:
            plan["should_charge_now"] = True
        data["catch_up_active"] = active
        data["session_behind"] = self._session_behind
        data["session_lost_minutes"] = round(self._session_lost_minutes, 1)

    def _track_lost_time(self, data: dict, plan: dict):
        """Count planned charging time that house load took, and replan on it.

        Measured in full-power minutes, so a slot throttled to half the planned
        power counts as half lost, and charging faster than planned pays back.
        Without a charger power or current sensor only full pauses count.
        """
        now = datetime.now()
        previous, self._lost_time_last_tick = self._lost_time_last_tick, now
        if not data.get("car_plugged", False):
            return
        if now - self._startup_time < timedelta(minutes=2):
            return

        if self._delivery_report_soc != self._last_sensor_soc:
            self._delivery_report_soc = self._last_sensor_soc
            self._delivered_kwh_since_report = 0.0
        if previous is None:
            return
        # A gap this long is a stall, not a measurement.
        minutes = min(max(0.0, (now - previous).total_seconds() / 60.0), 2.0)

        power = self._read_charger_power_kw(data)
        if power is not None and power >= MIN_POWER_SAMPLE_KW:
            self._delivered_kwh_since_report += power * minutes / 60.0

        if (
            not plan.get("should_charge_now")
            or self._catch_up_active
            or not plan.get("charging_schedule")
            or "Maintenance mode active" in plan.get("charging_summary", "")
        ):
            return
        self._locked_plan_target = float(plan.get("planned_target_soc", 0) or 0)

        charging = self._last_applied_state == "charging" and self._last_applied_amps > 0
        planned_kw = float(plan.get("charge_power_kw", 0) or 0)
        if not charging:
            lost = minutes
        elif power is None or planned_kw <= 0 or self._car_declines(data):
            lost = 0.0
        else:
            lost = minutes * (1.0 - power / planned_kw)

        self._lost_minutes = max(0.0, self._lost_minutes + lost)
        self._session_lost_minutes = max(0.0, self._session_lost_minutes + lost)
        if self._session_lost_minutes >= CATCH_UP_LOST_MINUTES:
            # Stays set for the session: a night that has been blocked once is
            # likely to be again, so room is used while it is there.
            self._session_behind = True

        if self._lost_minutes >= REPLAN_LOST_MINUTES and self._locked_plan is not None:
            self._add_log(
                f"Replanning: {self._lost_minutes:.0f} min of planned charging lost "
                f"to house load (estimated SoC {self._estimated_soc():.0f}%)"
            )
            self._lost_minutes = 0.0
            self._locked_plan = None
            self._locked_plan_soc = None

    async def _apply_charger_control(self, data: dict, plan: dict):
        if datetime.now() - self._startup_time < timedelta(minutes=2):
            return

        if not data.get("car_plugged", False):
            return

        should_charge = data.get("should_charge_now", False)
        safe_amps = math.floor(data.get("max_available_current", 0))

        # A car asking for a session after the plan is done gets one, rather
        # than being left waiting on a 0 A hold. See _evaluate_idle_assist.
        try:
            assist_now = self._evaluate_idle_assist(data, plan, should_charge, safe_amps)
        except Exception:
            _LOGGER.exception("Idle assist evaluation failed; holding the plan's decision")
            assist_now = self._end_idle_assist(None)
        data["idle_assist_active"] = assist_now

        maintenance_now = (
            "Maintenance mode active" in plan.get("charging_summary", "") and should_charge
        )

        # A safety cutoff holds its pause for a minimum time. Without it the
        # very next meter tick — which no longer carries the car's draw — reads
        # as headroom, the charger resumes, and the cycle repeats every twenty
        # seconds. Each of those pauses is a "connected but not charging" push
        # on the driver's phone; ten were counted in three and a half minutes.
        now = datetime.now()
        in_hold = (
            self._safety_hold_until is not None and now < self._safety_hold_until
        )
        if not in_hold:
            self._safety_hold_until = None
        elif assist_now:
            assist_now = self._end_idle_assist("pause held after a safety cutoff")
            data["idle_assist_active"] = False

        # Maintenance mode is intentionally 0A, so it must not be blocked by the
        # minimum 6A safety cutoff and must not count as overload prevention.
        if maintenance_now:
            target_amps = 0
            desired_state = "maintenance"
        else:
            if safe_amps < MIN_CHARGE_AMPS:
                if should_charge:
                    first_sighting = self._cutoff_pending_since is None
                    if first_sighting:
                        self._cutoff_pending_since = now
                    pending_for = (now - self._cutoff_pending_since).total_seconds()
                    if (
                        safe_amps > 0
                        and not in_hold
                        and pending_for < SAFETY_CUTOFF_CONFIRM_SECONDS
                    ):
                        # Marginal, not overloaded: the house alone still fits.
                        # Hold the floor for one more reading rather than pause
                        # on a single sample, which is usually the charger's own
                        # draw not yet reported back. 0 A is never marginal.
                        if first_sighting:
                            self._add_log(
                                f"Headroom {safe_amps}A is below the {MIN_CHARGE_AMPS}A "
                                f"floor; holding {MIN_CHARGE_AMPS}A until the next "
                                "reading confirms it"
                            )
                        safe_amps = MIN_CHARGE_AMPS
                    else:
                        if not in_hold:
                            self._add_log(
                                f"Safety Cutoff: Available {safe_amps}A is below minimum "
                                f"{MIN_CHARGE_AMPS}A. Pausing for at least "
                                f"{SAFETY_CUTOFF_HOLD_SECONDS}s."
                            )
                            self._safety_hold_until = now + timedelta(
                                seconds=SAFETY_CUTOFF_HOLD_SECONDS
                            )
                        # Track actual minutes lost to overload prevention
                        # (handles variable update intervals from P1 listener triggers)
                        if self._last_overload_check_time is not None:
                            elapsed_seconds = (now - self._last_overload_check_time).total_seconds()
                            elapsed_minutes = elapsed_seconds / 60.0
                            self.session_manager.add_overload_minutes(elapsed_minutes)
                        self._last_overload_check_time = now
                        should_charge = False
                else:
                    self._cutoff_pending_since = None
                    # Waiting between slots is not time lost to house load.
                    self._last_overload_check_time = None
            else:
                # Reset the overload check timer when not in overload state
                self._cutoff_pending_since = None
                self._last_overload_check_time = None
                if should_charge and in_hold:
                    should_charge = False

            if should_charge:
                target_amps = safe_amps
                desired_state = "charging"
            elif assist_now:
                target_amps = safe_amps
                desired_state = "assist"
            else:
                target_amps = 0
                desired_state = "paused"

        target_soc = int(plan.get("planned_target_soc", 80))
        is_starting = (
            desired_state == "charging" and self._last_applied_state != "charging"
        )

        if target_soc != self._last_applied_car_limit or is_starting:
            if self.conf_keys["car_limit"]:
                try:
                    await self.hass.services.async_call(
                        "number",
                        "set_value",
                        {"entity_id": self.conf_keys["car_limit"], "value": target_soc},
                        blocking=True,
                    )
                    self._last_applied_car_limit = target_soc
                    self._car_limit_write_time = datetime.now()
                    self._add_log(f"Set Car Limit: {target_soc}%")
                except Exception:
                    # Non-blocking: the charge plan is still valid without the
                    # car limit. But it must not fail silently — the virtual
                    # SoC clamp trusts _last_applied_car_limit.
                    _LOGGER.error(
                        "Failed to set car charge limit to %s%% via %s",
                        target_soc, self.conf_keys["car_limit"], exc_info=True,
                    )
            elif self.conf_keys.get("car_svc") and self.conf_keys.get("car_target_ent"):
                try:
                    full = self.conf_keys["car_svc"]
                    dom, svc = full.split(".", 1)
                    tid = self.conf_keys["car_target_ent"]
                    pl = {"ac_limit": target_soc, "dc_limit": target_soc}
                    if "." in tid:
                        pl["entity_id"] = tid
                    else:
                        pl["device_id"] = tid
                    await self.hass.services.async_call(dom, svc, pl, blocking=True)
                    self._last_applied_car_limit = target_soc
                    self._add_log(f"Service Call: Set Car Limit to {target_soc}%")
                except Exception as e:
                    _LOGGER.error(f"Car Limit Service Failed: {e}")

        if should_charge or desired_state == "assist":
            # Mark that we charged in this interval (only if we actually drew current)
            if target_amps > 0:
                self.session_manager.mark_charging_in_interval()

            if desired_state != self._last_applied_state and self._car_is_drawing(
                data.get("charger_status")
            ):
                # The charger is already delivering — typically after a restart
                # in the middle of a session. Zaptec refuses a resume for a
                # running session ("Resuming charging failed"), and while that
                # kept failing the state never became "charging", so every
                # cycle retried the switch and, via is_starting, rewrote the
                # car limit: a cloud call to the car every 30 s.
                self._add_log(
                    f"Charger already {data.get('charger_status')}; "
                    "taking over the running session"
                )
                self._last_applied_state = desired_state

            if desired_state != self._last_applied_state:
                try:
                    if self.conf_keys.get("zap_switch"):
                        await self.hass.services.async_call(
                            "switch",
                            SERVICE_TURN_ON,
                            {"entity_id": self.conf_keys["zap_switch"]},
                            blocking=True,
                        )
                        if desired_state == "assist":
                            state_msg = "ASSIST (car requested)"
                        elif target_amps > 0:
                            state_msg = "CHARGING"
                        else:
                            state_msg = "MAINTENANCE (0A)"
                        self._add_log(f"Switched Charging state to: {state_msg}")
                        self._add_log(f"Setting charger to {int(target_amps)}A")
                    elif self.conf_keys.get("zap_resume"):
                        await self.hass.services.async_call(
                            "button",
                            "press",
                            {"entity_id": self.conf_keys["zap_resume"]},
                            blocking=True,
                        )
                        self._add_log("Sent Resume command")
                        self._add_log(f"Setting charger to {int(target_amps)}A")
                    self._last_applied_state = desired_state
                except Exception as e:
                    _LOGGER.error(f"Failed to switch Zaptec state to CHARGING: {e}")

            if target_amps != self._last_applied_amps and self.conf_keys["zap_limit"]:
                try:
                    # Cap at Zaptec entity's max value to prevent out-of-range errors
                    zap_entity = self.hass.states.get(self.conf_keys["zap_limit"])
                    if zap_entity and hasattr(zap_entity.attributes, 'get'):
                        entity_max = zap_entity.attributes.get("max")
                        if entity_max is not None:
                            if target_amps > entity_max:
                                _LOGGER.warning(
                                    f"⚠️ Capping Zaptec limit from {target_amps}A to entity max {entity_max}A"
                                )
                                target_amps = entity_max
                    
                    await self.hass.services.async_call(
                        "number",
                        "set_value",
                        {
                            "entity_id": self.conf_keys["zap_limit"],
                            "value": target_amps,
                        },
                        blocking=True,
                    )
                    self._last_applied_amps = target_amps
                    self._note_limiter_write(data)
                    if target_amps > 0:
                        self._add_log(
                            f"Adjusted charger to {int(target_amps)}A (Load Balancing)"
                        )
                except Exception as e:
                    _LOGGER.error(f"Failed to set Zaptec limit: {e}")

        else:
            is_stopping = self._last_applied_state in ("charging", "maintenance", "assist")
            # _last_applied_amps is -1 after a plug-in or restart: we do not know
            # what the limiter holds, and it may still be open from an earlier
            # session. Pausing used to write 0 A only when stopping a charge we
            # had started, so a fresh plug-in found the limiter at 16 A and the
            # car charged at full power, at whatever the price, while the plan
            # said "waiting" (2026-11-17). Close it whenever it is not known to
            # be closed; once it is 0 this stays quiet, so there is no spam.
            limiter_not_closed = self._last_applied_amps != 0
            # A failed close is retried at most once a minute, not every tick:
            # the limiter is a cloud API, and an unthrottled retry is how the
            # Hyundai account got locked (2026-10-15).
            now_utc = datetime.now(timezone.utc)
            close_backoff = (
                not is_stopping
                and self._limiter_close_failed_at is not None
                and (now_utc - self._limiter_close_failed_at).total_seconds() < 60
            )

            if (is_stopping or limiter_not_closed) and not close_backoff and self.conf_keys["zap_limit"]:
                try:
                    await self.hass.services.async_call(
                        "number",
                        "set_value",
                        {"entity_id": self.conf_keys["zap_limit"], "value": 0},
                        blocking=True,
                    )
                    self._last_applied_amps = 0
                    self._note_limiter_write(data)
                    self._limiter_close_failed_at = None
                    self._add_log("Pausing: Set Zaptec limit to 0A")
                except Exception as e:
                    self._limiter_close_failed_at = now_utc
                    _LOGGER.error(f"Failed to set Zaptec limit to 0: {e}")

            if desired_state != self._last_applied_state:
                try:
                    if self.conf_keys.get("zap_switch"):
                        # If the car is plugged in, keep the charger enabled so the pilot
                        # signal stays present. Some vehicle integrations report the
                        # car as "unplugged" if the EVSE is fully disabled.
                        if data.get("car_plugged", False):
                            self._add_log("Paused (plugged): Keeping charger enabled")
                        else:
                            await self.hass.services.async_call(
                                "switch",
                                SERVICE_TURN_OFF,
                                {"entity_id": self.conf_keys["zap_switch"]},
                                blocking=True,
                            )
                            self._add_log("Switched Charging state to: PAUSED")
                    elif self.conf_keys.get("zap_stop"):
                        await self.hass.services.async_call(
                            "button",
                            "press",
                            {"entity_id": self.conf_keys["zap_stop"]},
                            blocking=True,
                        )
                        self._add_log("Sent Stop command")
                    self._last_applied_state = desired_state
                except Exception as e:
                    _LOGGER.error(f"Failed to switch Zaptec state to PAUSED: {e}")

    def _note_limiter_write(self, data: dict):
        """Remember when the limiter was last written and what the meter read."""
        try:
            self._last_limiter_write_time = datetime.now(timezone.utc)
        except Exception:
            self._last_limiter_write_time = None
            return
        self._limiter_write_meter = (
            float(data.get("p1_l1", 0.0) or 0.0),
            float(data.get("p1_l2", 0.0) or 0.0),
            float(data.get("p1_l3", 0.0) or 0.0),
        )

    def _charger_currents_for_balancing(self, data: dict) -> tuple[dict, bool]:
        """Load-balancing inputs with charger readings that lag the meter corrected.

        The house meter ticks every few seconds and the coordinator refreshes on
        each tick, but the charger integration reports its per-phase current a
        second or three later. So on the first tick after a limiter write the
        meter already carries the car's new draw while the charger sensor still
        describes the old one, and calculate_load_balancing books the difference
        as house load. On a resume that reads as an overload and pauses the
        charger; the next tick is low again, it resumes, and the loop runs until
        the two polls happen to land the other way round. Measured live:
        meter 18.1 A, charger 0.05 A, "available 0 A" — with 12.9 A of house.

        A charger reading that predates the last write is therefore corrected
        by the meter's own change since that write, clamped to what could
        possibly be the charger's: never below 0, never above the larger of the
        commanded and the previously reported current. That covers a resume
        (0 + rise), a reduction (old - fall), a pause (old - old) and a car
        that only draws on one phase (the other phases did not rise). The
        error is the house's own change over those few seconds. Anything else
        — no charger sensor, no write yet, the meter not ticked since, or the
        grace window over — leaves the data untouched.

        Returns the inputs to use and whether anything was substituted.
        """
        try:
            return self._substitute_stale_charger_readings(data)
        except Exception:
            # Never let bookkeeping take the safety loop down: the raw
            # readings are what every install ran on before this existed.
            _LOGGER.debug("Stale-reading correction skipped", exc_info=True)
            return data, False

    def _substitute_stale_charger_readings(self, data: dict) -> tuple[dict, bool]:
        write = self._last_limiter_write_time
        meter_at = data.get("p1_reported_at")
        if (
            write is None
            or meter_at is None
            or self._limiter_write_meter is None
            or self._last_applied_amps is None
            or self._last_applied_amps < 0
        ):
            return data, False
        now = datetime.now(timezone.utc)
        if now - write > timedelta(seconds=STALE_CHARGER_READING_GRACE_SECONDS):
            return data, False
        if meter_at < write:
            # The meter has not ticked since the write either; both readings
            # describe the same moment and agree with each other.
            return data, False

        commanded = float(self._last_applied_amps)
        stamps = data.get("charger_reported_at") or {}
        substituted = {}
        for idx, key in enumerate(("ch_l1", "ch_l2", "ch_l3")):
            if not self.conf_keys.get(key):
                continue
            reported_at = stamps.get(key)
            if reported_at is not None and reported_at >= write:
                continue
            old_reading = float(data.get(key, 0.0) or 0.0)
            meter_now = float(data.get(f"p1_l{idx + 1}", 0.0) or 0.0)
            rise = meter_now - self._limiter_write_meter[idx]
            ceiling = max(commanded, old_reading)
            substituted[key] = min(ceiling, max(0.0, old_reading + rise))
        if not substituted:
            return data, False

        _LOGGER.debug(
            "Charger readings predate the limiter write; using meter change instead: %s",
            substituted,
        )
        adjusted = dict(data)
        adjusted.update(substituted)
        return adjusted, True

    def _fetch_sensor_data(self) -> dict:
        data = {}

        def get_float(entity_id):
            if not entity_id:
                return 0.0
            state = self.hass.states.get(entity_id)
            if state is None or state.state in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                return 0.0
            try:
                return float(state.state)
            except ValueError:
                return 0.0

        def get_state(entity_id):
            return self.hass.states.get(entity_id) if entity_id else None

        data["p1_l1"] = get_float(self.conf_keys["p1_l1"])
        data["p1_l2"] = get_float(self.conf_keys["p1_l2"])
        data["p1_l3"] = get_float(self.conf_keys["p1_l3"])
        data["car_soc"] = get_float(self.conf_keys["car_soc"])
        data["ch_l1"] = get_float(self.conf_keys.get("ch_l1"))
        data["ch_l2"] = get_float(self.conf_keys.get("ch_l2"))
        data["ch_l3"] = get_float(self.conf_keys.get("ch_l3"))
        # Read Zaptec limiter value for load balancing fallback
        data["zap_limit_value"] = get_float(self.conf_keys.get("zap_limit"))

        # When each reading was taken, so load balancing can tell a charger
        # sensor that has not caught up with the meter from one that has.
        def reported_at(entity_id):
            state = get_state(entity_id)
            if state is None:
                return None
            stamp = getattr(state, "last_reported", None) or getattr(
                state, "last_updated", None
            )
            # The real class, via the module: tests patch this file's
            # `datetime` name with a mock, and a mock passes any attribute check.
            if not isinstance(stamp, _dt.datetime):
                return None
            try:
                return stamp.astimezone(timezone.utc)
            except (TypeError, ValueError):
                return None

        meter_stamps = [
            reported_at(self.conf_keys.get(k)) for k in ("p1_l1", "p1_l2", "p1_l3")
        ]
        meter_stamps = [s for s in meter_stamps if s is not None]
        data["p1_reported_at"] = max(meter_stamps) if meter_stamps else None
        data["charger_reported_at"] = {
            k: reported_at(self.conf_keys.get(k)) for k in ("ch_l1", "ch_l2", "ch_l3")
        }

        # The charger's own session state, when one is configured. Normalised
        # here so every consumer compares the same lowercase string.
        status_state = get_state(self.conf_keys.get("charger_status"))
        if status_state and status_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            data["charger_status"] = str(status_state.state).strip().lower()
        else:
            data["charger_status"] = None

        plugged_state = get_state(self.conf_keys["car_plugged"])
        if plugged_state:
            raw_state = str(plugged_state.state)
            normalized = raw_state.strip().lower()

            truthy_states = {
                "on",
                "true",
                "connected",
                "charging",
                "full",
                "plugged_in",
                "plugged",
                "yes",
                "y",
                "1",
            }
            falsy_states = {
                "off",
                "false",
                "disconnected",
                "unplugged",
                "no",
                "n",
                "0",
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
            }

            if normalized in truthy_states:
                data["car_plugged"] = True
            elif normalized in falsy_states:
                data["car_plugged"] = False
            else:
                # Fallback: numeric parsing (e.g. 0/1, 0.0/1.0)
                try:
                    data["car_plugged"] = float(normalized) > 0
                except ValueError:
                    data["car_plugged"] = False
                    if self._last_unknown_plugged_state != normalized:
                        self._last_unknown_plugged_state = normalized
                        _LOGGER.warning(
                            "Unexpected plugged sensor state for %s: '%s' (treating as unplugged)",
                            self.conf_keys.get("car_plugged"),
                            raw_state,
                        )
        else:
            data["car_plugged"] = False
        price_entity = self.conf_keys.get("price")
        data["price_data"] = (
            self.hass.states.get(price_entity).attributes
            if price_entity and self.hass.states.get(price_entity)
            else {}
        )
        return data

    async def _handle_plugged_event(self, is_plugged, data):
        """Handle logic when car is plugged/unplugged."""
        if is_plugged and not self.previous_plugged_state:
            self.session_manager.start_session(data.get("car_soc", 0))
            self.manual_override_active = False
            
            # CRITICAL FIX: Clear old session state to prevent buffer logic from interfering
            # When car plugs in, we MUST clear any buffered state from previous session
            self._last_scheduled_end = None
            self._last_applied_state = None
            self._last_applied_amps = -1
            self._last_applied_car_limit = -1
            
            # Clear locked plan for new session
            self._locked_plan = None
            self._locked_plan_soc = None

            self._locked_plan_target = None
            self._reset_lost_time()

            self._reset_session_savings()

            # Start a fresh measurement window; whatever happened to the pack
            # while it was away from this charger tells us nothing about it.
            self._reset_learning_window()

            # Reset overload prevention timer for new session
            self._last_overload_check_time = None

            # A fresh cable means a fresh assist budget.
            self._idle_assist_minutes = 0.0
            self._end_idle_assist(None)
            
            # Reset automatic image generation tracking for new session
            self._last_plan_image_signature = None
            
            # If we missed a session finalization, it's too late now, start fresh.
            try:
                # Reset inputs to defaults
                std_time = self.user_settings.get(ENTITY_DEPARTURE_TIME, time(7, 0))
                self.set_user_input(ENTITY_DEPARTURE_OVERRIDE, std_time, internal=True)
                self.user_settings[ENTITY_DEPARTURE_OVERRIDE] = std_time
                
                std_target = self.user_settings.get(ENTITY_TARGET_SOC, 80)
                self.set_user_input(ENTITY_TARGET_OVERRIDE, std_target, internal=True)
                self.user_settings[ENTITY_TARGET_OVERRIDE] = std_target

                # Potentially zaptec specific resume
                if self.conf_keys.get("zap_switch") and self.conf_keys.get("zap_resume"):
                    pass # Keep existing logic logic if present
            except Exception:
                _LOGGER.error("Failed to reset session state on plug-in", exc_info=True)

        if not is_plugged and self.previous_plugged_state:
            await self._finalize_session(final_soc=self._final_soc_for_report(data))
            self.manual_override_active = False
            
            # Clear image generation tracking for next session
            self._last_plan_image_signature = None
            
            # Clear locked plan when car unplugs
            self._locked_plan = None
            self._locked_plan_soc = None

            self._reset_learning_window()

            # Reset overload prevention timer
            self._last_overload_check_time = None

            std_time = self.user_settings.get(ENTITY_DEPARTURE_TIME, time(7, 0))
            self.set_user_input(ENTITY_DEPARTURE_OVERRIDE, std_time, internal=True)
            self.user_settings[ENTITY_DEPARTURE_OVERRIDE] = std_time

            std_target = self.user_settings.get(ENTITY_TARGET_SOC, 80)
            self.set_user_input(ENTITY_TARGET_OVERRIDE, std_target, internal=True)
            self.user_settings[ENTITY_TARGET_OVERRIDE] = std_target

            self._save_data()

            if self.conf_keys.get("zap_switch"):
                try:
                    await self.hass.services.async_call(
                        "switch",
                        SERVICE_TURN_OFF,
                        {"entity_id": self.conf_keys["zap_switch"]},
                        blocking=True,
                    )
                except Exception:
                    _LOGGER.error(
                        "Failed to turn off charger switch %s",
                        self.conf_keys["zap_switch"], exc_info=True,
                    )
            # Leave the limiter closed for the next car. The plug sensor can lag
            # the charger by a minute, and load balancing keeps writing current
            # in that gap (16 A on 2026-11-17), which then sat there all day.
            if self.conf_keys.get("zap_limit"):
                try:
                    await self.hass.services.async_call(
                        "number",
                        "set_value",
                        {"entity_id": self.conf_keys["zap_limit"], "value": 0},
                        blocking=True,
                    )
                    self._last_applied_amps = 0
                    self._add_log("Unplugged: Set Zaptec limit to 0A")
                except Exception:
                    self._last_applied_amps = -1
                    _LOGGER.error(
                        "Failed to close charger limit %s on unplug",
                        self.conf_keys["zap_limit"], exc_info=True,
                    )
            self._last_applied_state = "paused"
            self._last_applied_car_limit = -1
            self._last_scheduled_end = None

        self.previous_plugged_state = is_plugged

    def _final_soc_for_report(self, data: dict) -> float | None:
        """Pick the best SoC to close a session report on.

        _handle_plugged_event runs before _update_virtual_soc, so at this point
        data["car_soc"] is this cycle's raw sensor reading while _virtual_soc is
        the estimate as of the previous cycle. Neither is always right:

        - if the car reported a new value this cycle, that reading is the truth
          and the estimate has not caught up to it yet;
        - if it did not, the reading is the stale value the estimate exists to
          paper over, and the estimate is closer.

        So prefer a genuinely fresh reading, and fall back to the estimate.
        """
        sensor_soc = data.get("car_soc")
        try:
            sensor_soc = float(sensor_soc) if sensor_soc is not None else None
        except (TypeError, ValueError):
            sensor_soc = None

        reported_fresh = (
            sensor_soc is not None
            and self._last_sensor_soc is not None
            and abs(sensor_soc - self._last_sensor_soc) > 0.05
        )
        if reported_fresh:
            return sensor_soc
        return self._virtual_soc or sensor_soc

    def _record_session_data(self, data):
        self.session_manager.record_data_point(
            data, self.user_settings, self._last_applied_amps, self._last_applied_state
        )

    async def _finalize_session(self, final_soc=None):
        report = self.session_manager.stop_session(self.user_settings, self.currency, final_soc=final_soc)
        
        # The single place a completed session is counted. The efficiency
        # evaluator used to increment this too, so one plug-in could add two or
        # more, which ran the count past the 10-session threshold — and dropped
        # the learning-phase safety buffer — after a handful of real sessions.
        # Measurements are counted separately, as LEARNING_MEASUREMENTS.
        interval_mode = self.conf_keys.get("refresh_int", REFRESH_NEVER)
        if interval_mode == REFRESH_AT_TARGET and report:
            sessions = self.learning_state.get(LEARNING_SESSIONS, 0) + 1
            self.learning_state[LEARNING_SESSIONS] = sessions
            _LOGGER.info("📚 Learning session %d completed", sessions)
            self._save_data()
        
        if report:
            try:
                _LOGGER.info("📸 Auto-generating session report image (car unplugged)")
                save_path = self.hass.config.path(
                    "www", "ev_optimizer_last_session.png"
                )
                await self.hass.async_add_executor_job(
                    generate_report_image, report, save_path
                )
                self._add_log("Session Report Image Auto-Generated")
            except Exception as e:
                _LOGGER.warning(f"Could not auto-generate report image: {e}")
    
    @staticmethod
    def _write_text_file(file_path: str, contents: str):
        """Blocking write, intended to be handed to an executor."""
        import os

        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w") as handle:
            handle.write(contents)

    async def _async_save_dump(self, dump: dict, label: str) -> str | None:
        """Persist a debug dump without blocking the event loop.

        `open()` and `os.makedirs` on the loop make Home Assistant log a
        blocking-call warning, and these payloads are large enough that the
        write is genuinely felt.
        """
        file_path = dump.get("_file_path")
        contents = dump.get("_json")
        if not file_path or contents is None:
            return None
        try:
            await self.hass.async_add_executor_job(
                self._write_text_file, file_path, contents
            )
        except Exception:
            _LOGGER.error("Failed to save %s to %s", label, file_path, exc_info=True)
            return None

        _LOGGER.info("✅ %s saved to: %s", label, file_path)
        self._last_debug_dump_path = file_path
        self._last_debug_dump_size = len(contents.encode("utf-8"))
        self._last_debug_dump_time = datetime.now()
        return file_path

    async def async_dump_debug_state(self) -> dict:
        """Build the debug dump and write it to disk off the loop."""
        dump = self.dump_debug_state()
        await self._async_save_dump(dump, "Debug dump")
        return dump

    async def async_dump_custom_scenario(self) -> dict:
        """Build the custom scenario and write it to disk off the loop."""
        dump = self.dump_custom_scenario()
        await self._async_save_dump(dump, "Custom scenario")
        return dump

    def dump_debug_state(self) -> dict:
        """Dump complete state for debugging/simulation purposes.
        
        Returns a comprehensive snapshot of all inputs to the planner that can be
        used to reproduce the exact charging decision in isolation.
        """
        import json
        from datetime import datetime
        
        _LOGGER.debug("🔍 Starting debug state dump...")
        
        # Get current data snapshot
        data = self.data if self.data else {}
        
        # Build comprehensive debug dump
        debug_dump = {
            "timestamp": datetime.now().isoformat(),
            "description": "Complete state dump for ev_optimizer debugging/simulation",
            
            # Configuration
            "config_settings": self.config_settings.copy(),
            
            # User settings from UI
            "user_settings": {
                ENTITY_TARGET_SOC: self.user_settings.get(ENTITY_TARGET_SOC, 80),
                ENTITY_MIN_SOC: self.user_settings.get(ENTITY_MIN_SOC, 20),
                ENTITY_DEPARTURE_TIME: str(self.user_settings.get(ENTITY_DEPARTURE_TIME, time(7, 0))),
                ENTITY_DEPARTURE_OVERRIDE: str(self.user_settings.get(ENTITY_DEPARTURE_OVERRIDE, time(7, 0))),
                ENTITY_SMART_SWITCH: self.user_settings.get(ENTITY_SMART_SWITCH, True),
                ENTITY_TARGET_OVERRIDE: self.user_settings.get(ENTITY_TARGET_OVERRIDE, 80),
                ENTITY_PRICE_LIMIT_1: self.user_settings.get(ENTITY_PRICE_LIMIT_1, 0.5),
                ENTITY_TARGET_SOC_1: self.user_settings.get(ENTITY_TARGET_SOC_1, 100),
                ENTITY_PRICE_LIMIT_2: self.user_settings.get(ENTITY_PRICE_LIMIT_2, 1.5),
                ENTITY_TARGET_SOC_2: self.user_settings.get(ENTITY_TARGET_SOC_2, 80),
                ENTITY_PRICE_EXTRA_FEE: self.user_settings.get(ENTITY_PRICE_EXTRA_FEE, 0.0),
                ENTITY_PRICE_VAT: self.user_settings.get(ENTITY_PRICE_VAT, 0.0),
            },
            
            # State flags
            "manual_override_active": self.manual_override_active,
            "previous_plugged_state": self.previous_plugged_state,
            
            # Current sensor data
            "sensor_data": {
                "car_soc": data.get("car_soc"),
                "car_plugged": data.get("car_plugged"),
                "car_limit": data.get("car_limit"),
                "p1_l1": data.get("p1_l1"),
                "p1_l2": data.get("p1_l2"),
                "p1_l3": data.get("p1_l3"),
                "ch_l1": data.get("ch_l1"),
                "ch_l2": data.get("ch_l2"),
                "ch_l3": data.get("ch_l3"),
                "zap_limit_value": data.get("zap_limit_value"),
            },
            
            # Price data (critical for reproducing decisions)
            "price_data": {
                "today": data.get("price_data", {}).get("today", []),
                "tomorrow": data.get("price_data", {}).get("tomorrow", []),
                "tomorrow_valid": data.get("price_data", {}).get("tomorrow_valid", False),
                "expected_arrival_time": self._get_expected_price_arrival_time(),
                "arrival_history": self.learning_state.get(LEARNING_PRICE_ARRIVAL, []),
            },
            
            # Calendar events if any
            "calendar_events": data.get("calendar_events", []),
            
            # Session state
            "session_info": {
                "overload_prevention_minutes": self.session_manager.overload_prevention_minutes,
                "session_active": self.session_manager.current_session is not None,
            },
            
            # Efficiency learning state
            "efficiency_learning": {
                "enabled": self.entry.options.get(CONF_CAR_REFRESH_INTERVAL, self.entry.data.get(CONF_CAR_REFRESH_INTERVAL)) in [
                    REFRESH_AT_TARGET, REFRESH_1_HOUR, REFRESH_2_HOURS, REFRESH_3_HOURS, REFRESH_4_HOURS
                ],
                "learned_loss_pct": self.learning_state.get(LEARNING_CHARGER_LOSS, 0.0),
                "confidence": self.learning_state.get(LEARNING_CONFIDENCE, 0),
                "sessions_completed": self.learning_state.get(LEARNING_SESSIONS, 0),
                "measurements_taken": self.learning_state.get(LEARNING_MEASUREMENTS, 0),
                "model_version": self.learning_state.get(LEARNING_MODEL_VERSION),
                "locked": self.learning_state.get(LEARNING_LOCKED, False),
                "configured_loss_pct": float(self.entry.options.get(CONF_CHARGER_LOSS, self.entry.data.get(CONF_CHARGER_LOSS, DEFAULT_LOSS))),
                "last_refresh": self.learning_state.get(LEARNING_LAST_REFRESH),
                "measurement_history": self.learning_state.get(LEARNING_HISTORY, []),
                "explanation": self._get_learning_explanation(),
            },
            
            # Latest plan output (for comparison)
            "last_plan": {
                "should_charge_now": data.get("should_charge_now", False),
                "planned_target_soc": data.get("planned_target_soc"),
                "scheduled_start": data.get("scheduled_start"),
                "departure_time": data.get("plan_departure_time"),
                "charging_summary": data.get("charging_summary", ""),
            },
            
            # Entity configurations (for reference)
            "entity_ids": {k: v for k, v in self.conf_keys.items() if v},
        }
        
        json_dump = json.dumps(debug_dump, indent=2, default=str)
        debug_dump["_json"] = json_dump
        debug_dump["_file_path"] = self.hass.config.path(
            "www", "ev_optimizer_debug_dump.json"
        )

        _LOGGER.info("=" * 80)
        _LOGGER.info("DEBUG STATE DUMP")
        _LOGGER.info("=" * 80)
        _LOGGER.info(json_dump)
        _LOGGER.info("=" * 80)

        return debug_dump

    def dump_custom_scenario(self) -> dict:
        """Dump custom debug scenario using debug input fields.
        
        Uses the 4 debug entities (current_time, departure_time, current_soc, target_soc)
        along with all other current configuration and sensor values.
        If tomorrow's prices are missing, copies today's prices.
        """
        import json
        from datetime import datetime, timedelta
        
        _LOGGER.debug("🔍 Starting custom debug scenario dump...")
        
        # Get debug field values
        debug_current_time = self.user_settings.get(ENTITY_DEBUG_CURRENT_TIME, time(0, 0))
        debug_departure_time = self.user_settings.get(ENTITY_DEBUG_DEPARTURE_TIME, time(7, 0))
        debug_current_soc = self.user_settings.get(ENTITY_DEBUG_CURRENT_SOC, 50.0)
        debug_target_soc = self.user_settings.get(ENTITY_DEBUG_TARGET_SOC, 80.0)
        
        # Build timestamp from debug current time (use today's date)
        now = datetime.now()
        custom_timestamp = now.replace(
            hour=debug_current_time.hour,
            minute=debug_current_time.minute,
            second=0,
            microsecond=0
        )
        
        # Get current data snapshot
        data = self.data if self.data else {}
        
        # Handle price data with fallback
        price_data = data.get("price_data", {})
        today_prices = price_data.get("today", [])
        tomorrow_prices = price_data.get("tomorrow", [])
        tomorrow_valid = price_data.get("tomorrow_valid", False)
        
        # If tomorrow prices missing, fake them by copying today's
        if not tomorrow_prices or not tomorrow_valid:
            _LOGGER.info("⚠️ Tomorrow prices not available, faking with today's prices")
            tomorrow_prices = today_prices.copy() if today_prices else []
            tomorrow_valid = True
        
        # Build comprehensive debug dump
        custom_dump = {
            "timestamp": custom_timestamp.isoformat(),
            "description": "Custom debug scenario using debug input fields",
            "debug_fields_used": {
                "current_time": str(debug_current_time),
                "departure_time": str(debug_departure_time),
                "current_soc": debug_current_soc,
                "target_soc": debug_target_soc,
            },
            
            # Configuration
            "config_settings": self.config_settings.copy(),
            
            # User settings from UI (use debug target, but keep other settings)
            "user_settings": {
                ENTITY_TARGET_SOC: debug_target_soc,  # Use debug target
                ENTITY_MIN_SOC: self.user_settings.get(ENTITY_MIN_SOC, 20),
                ENTITY_DEPARTURE_TIME: str(debug_departure_time),  # Use debug departure
                ENTITY_DEPARTURE_OVERRIDE: str(debug_departure_time),  # Use debug departure
                ENTITY_SMART_SWITCH: self.user_settings.get(ENTITY_SMART_SWITCH, True),
                ENTITY_TARGET_OVERRIDE: debug_target_soc,  # Use debug target
                ENTITY_PRICE_LIMIT_1: self.user_settings.get(ENTITY_PRICE_LIMIT_1, 0.5),
                ENTITY_TARGET_SOC_1: self.user_settings.get(ENTITY_TARGET_SOC_1, 100),
                ENTITY_PRICE_LIMIT_2: self.user_settings.get(ENTITY_PRICE_LIMIT_2, 1.5),
                ENTITY_TARGET_SOC_2: self.user_settings.get(ENTITY_TARGET_SOC_2, 80),
                ENTITY_PRICE_EXTRA_FEE: self.user_settings.get(ENTITY_PRICE_EXTRA_FEE, 0.0),
                ENTITY_PRICE_VAT: self.user_settings.get(ENTITY_PRICE_VAT, 0.0),
            },
            
            # State flags
            "manual_override_active": self.manual_override_active,
            "previous_plugged_state": True,  # Assume plugged for scenario
            
            # Current sensor data (with custom SoC)
            "sensor_data": {
                "car_soc": debug_current_soc,  # Use debug SoC
                "car_plugged": True,  # Assume plugged for scenario
                "car_limit": data.get("car_limit"),
                "p1_l1": data.get("p1_l1"),
                "p1_l2": data.get("p1_l2"),
                "p1_l3": data.get("p1_l3"),
                "ch_l1": data.get("ch_l1"),
                "ch_l2": data.get("ch_l2"),
                "ch_l3": data.get("ch_l3"),
                "zap_limit_value": data.get("zap_limit_value"),
            },
            
            # Price data (with fallback logic applied)
            "price_data": {
                "today": today_prices,
                "tomorrow": tomorrow_prices,
                "tomorrow_valid": tomorrow_valid,
                "prices_faked": not price_data.get("tomorrow_valid", False),
            },
            
            # Calendar events if any
            "calendar_events": data.get("calendar_events", []),
            
            # Efficiency learning state
            "efficiency_learning": {
                "learned_loss_pct": self.learning_state.get(LEARNING_CHARGER_LOSS, 0.0),
                "confidence": self.learning_state.get(LEARNING_CONFIDENCE, 0),
                "locked": self.learning_state.get(LEARNING_LOCKED, False),
                "configured_loss_pct": float(self.entry.options.get(CONF_CHARGER_LOSS, self.entry.data.get(CONF_CHARGER_LOSS, DEFAULT_LOSS))),
            },
        }
        
        json_dump = json.dumps(custom_dump, indent=2, default=str)
        custom_dump["_json"] = json_dump
        custom_dump["_file_path"] = self.hass.config.path(
            "www", "ev_optimizer_custom_scenario.json"
        )

        _LOGGER.info("=" * 80)
        _LOGGER.info("CUSTOM DEBUG SCENARIO")
        _LOGGER.info("=" * 80)
        _LOGGER.info(f"Current Time: {debug_current_time}")
        _LOGGER.info(f"Departure: {debug_departure_time}")
        _LOGGER.info(f"Current SoC: {debug_current_soc}%")
        _LOGGER.info(f"Target SoC: {debug_target_soc}%")
        _LOGGER.info("=" * 80)

        return custom_dump

    def _track_price_arrival(self, price_data: dict):
        """Track when tomorrow's prices become available to learn the pattern."""
        tomorrow_valid = price_data.get("tomorrow_valid", False) or bool(price_data.get("tomorrow"))

        # The first observation after a restart is not an arrival — tomorrow's
        # prices were most likely already there before Home Assistant came up.
        # Recording it anyway stamped a bogus arrival at whatever time the
        # restart happened, which then dragged the learned average around.
        if self._price_arrival_priming:
            self._price_arrival_priming = False
            self._last_tomorrow_valid = tomorrow_valid
            return

        # Detect transition from no tomorrow prices to having tomorrow prices
        if tomorrow_valid and not self._last_tomorrow_valid:
            now = datetime.now()
            arrival_time = now.strftime("%H:%M")

            price_arrivals = self.learning_state.get(LEARNING_PRICE_ARRIVAL, [])
            today_iso = now.date().isoformat()
            if any(entry.get("date") == today_iso for entry in price_arrivals):
                # Already recorded an arrival for this date; a second one means
                # the sensor flapped, not that prices arrived twice.
                self._last_tomorrow_valid = tomorrow_valid
                return

            price_arrivals.append({
                "date": now.date().isoformat(),
                "time": arrival_time,
                "timestamp": now.isoformat(),
            })
            
            # Keep only last 14 entries
            price_arrivals = price_arrivals[-14:]
            self.learning_state[LEARNING_PRICE_ARRIVAL] = price_arrivals
            
            _LOGGER.info(f"📅 Tomorrow's prices detected at {arrival_time}. Learning pattern ({len(price_arrivals)} samples).")
            
            # Save learning state
            self._save_data()
        
        self._last_tomorrow_valid = tomorrow_valid
    
    def _get_expected_price_arrival_time(self) -> str | None:
        """Calculate expected time when tomorrow's prices typically arrive."""
        price_arrivals = self.learning_state.get(LEARNING_PRICE_ARRIVAL, [])
        
        if len(price_arrivals) < 3:
            return None  # Need at least 3 samples to be confident
        
        # Parse times and calculate average
        from datetime import datetime as dt
        times_in_minutes = []
        
        for entry in price_arrivals:
            try:
                time_str = entry.get("time", "")
                parts = time_str.split(":")
                if len(parts) == 2:
                    hours = int(parts[0])
                    minutes = int(parts[1])
                    total_minutes = hours * 60 + minutes
                    times_in_minutes.append(total_minutes)
            except (ValueError, AttributeError):
                continue
        
        if not times_in_minutes:
            return None
        
        # Calculate average time
        avg_minutes = sum(times_in_minutes) // len(times_in_minutes)
        avg_hours = avg_minutes // 60
        avg_mins = avg_minutes % 60
        
        return f"{avg_hours:02d}:{avg_mins:02d}"

    def _get_learning_explanation(self) -> str:
        """Generate a human-readable explanation of the learning state."""
        # Helper to get config from Options (new) or Data (initial)
        def get_conf(key, default=None):
            return self.entry.options.get(key, self.entry.data.get(key, default))
        
        refresh_mode = get_conf(CONF_CAR_REFRESH_INTERVAL)
        
        # Check if learning is enabled
        if refresh_mode not in [REFRESH_AT_TARGET, REFRESH_1_HOUR, REFRESH_2_HOURS, REFRESH_3_HOURS, REFRESH_4_HOURS]:
            return "Adaptive efficiency learning is DISABLED. Car refresh mode is set to 'Never' or not configured. The system uses the fixed configured loss percentage."
        
        # Learning is enabled
        configured_loss = float(get_conf(CONF_CHARGER_LOSS, DEFAULT_LOSS))
        learned_loss = self.learning_state.get(LEARNING_CHARGER_LOSS, configured_loss)
        confidence = self.learning_state.get(LEARNING_CONFIDENCE, 0)
        sessions = self.learning_state.get(LEARNING_SESSIONS, 0)
        measurements = self.learning_state.get(LEARNING_MEASUREMENTS, 0)
        locked = self.learning_state.get(LEARNING_LOCKED, False)
        history = self.learning_state.get(LEARNING_HISTORY, [])
        
        lines = ["Adaptive efficiency learning is ENABLED."]
        lines.append(f"Refresh mode: {refresh_mode}")
        lines.append("")
        
        # Status
        if locked:
            lines.append("Status: LOCKED ✓")
            lines.append(f"The system has converged on {learned_loss:.1f}% efficiency loss with high confidence (8+/10).")
            lines.append(f"Completed {sessions} learning sessions. No longer applying safety buffer or frequent refreshes.")
        elif sessions >= 10:
            lines.append("Status: LEARNING COMPLETE (unlocked)")
            lines.append(f"Completed {sessions} learning sessions but confidence is {confidence}/10 (below lock threshold of 8).")
            lines.append(f"Current efficiency loss: {learned_loss:.1f}% (configured baseline: {configured_loss:.1f}%)")
        elif sessions > 0:
            lines.append(f"Status: ACTIVELY LEARNING ({sessions}/10 sessions)")
            lines.append(f"Current efficiency loss: {learned_loss:.1f}% (started from: {configured_loss:.1f}%)")
            lines.append(f"Confidence: {confidence}/10 (needs 8+ to lock)")
            lines.append("The system adds a 30-minute safety buffer to charging plans during learning.")
        else:
            lines.append("Status: NOT STARTED")
            lines.append(f"Using configured loss: {configured_loss:.1f}%")
            lines.append("Learning will begin on the first charging session with Smart Refresh enabled.")
        
        lines.append("")
        
        # Learning progress
        if sessions > 0 or measurements > 0:
            lines.append("Learning Progress:")
            lines.append(f"  • Sessions completed: {sessions}")
            lines.append(f"  • Measurements taken: {measurements}")
            lines.append(f"  • Confidence level: {confidence}/10")

            if history:
                last = history[-1]
                lines.append(f"  • Last measurement: {last.get('timestamp', 'unknown')}")
                predicted = last.get("predicted_gain")
                observed = last.get("observed_gain")
                if predicted is not None and observed is not None:
                    lines.append(
                        f"  • Last window: predicted +{predicted:.1f}%, "
                        f"measured +{observed:.1f}% "
                        f"(implied loss {last.get('implied_loss_pct', 0):.1f}%)"
                    )

            lines.append("")
            lines.append("How it works:")
            lines.append("  • Each measurement runs between two SoC readings the car actually reported,")
            lines.append("    so the car's reporting delay cancels out instead of skewing the result")
            lines.append("  • The predicted gain over that window is compared with the measured gain,")
            lines.append("    which gives a direct estimate of the real loss")
            lines.append("  • That estimate is blended into the running value, in smaller steps as")
            lines.append("    confidence grows; confidence rises while measurements agree")
            lines.append("  • Windows containing unmeasured or clamped charge are discarded")
            lines.append("  • Locks at confidence 8/10 for stable long-term use")

        return "\n".join(lines)
