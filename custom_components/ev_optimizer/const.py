"""Constants for the EV Optimizer integration."""

DOMAIN = "ev_optimizer"

# Configuration Keys
CONF_CAR_SOC_SENSOR = "car_soc_sensor"
CONF_CAR_PLUGGED_SENSOR = "car_plugged_sensor"
CONF_CAR_CAPACITY = "car_capacity"
CONF_CAR_CHARGING_LEVEL_ENTITY = "car_charging_level_entity"

# Car Integration Settings (Merged)
CONF_CAR_ENTITY_ID = "car_entity_id"  # Shared Vehicle Entity/Device
CONF_CAR_LIMIT_SERVICE = (
    "car_limit_service"  # Service to set limit (e.g. set_charge_limits)
)
CONF_CAR_REFRESH_ACTION = (
    "car_refresh_action"  # Service to force refresh (e.g. force_update)
)
CONF_CAR_REFRESH_INTERVAL = "car_refresh_interval"  # Refresh Strategy

CONF_PRICE_SENSOR = "price_sensor"
CONF_P1_L1 = "p1_l1_sensor"
CONF_P1_L2 = "p1_l2_sensor"
CONF_P1_L3 = "p1_l3_sensor"
CONF_ZAPTEC_LIMITER = "zaptec_current_limiter"
CONF_ZAPTEC_STOP = "zaptec_stop_button"
CONF_ZAPTEC_RESUME = "zaptec_resume_button"
CONF_ZAPTEC_SWITCH = "zaptec_switch"
CONF_MAX_FUSE = "max_fuse"
CONF_CHARGER_LOSS = "charger_loss"
CONF_CURRENCY = "currency"
CONF_CALENDAR_ENTITY = "calendar_entity"

# Charger Current Sensors
CONF_CHARGER_CURRENT_L1 = "charger_current_l1"
CONF_CHARGER_CURRENT_L2 = "charger_current_l2"
CONF_CHARGER_CURRENT_L3 = "charger_current_l3"

# Optional: a power sensor reading what the charger actually delivers (W or kW).
# The most direct source for how fast this setup really charges. Entirely
# optional — without it the figure is derived from the per-phase current
# sensors, and without those from the fuse rating.
CONF_CHARGER_POWER_SENSOR = "charger_power_sensor"

# Optional: a cumulative energy sensor for the charger (kWh, total_increasing).
# The best available ground truth — it needs no voltage or phase-count
# assumption and cannot drift, because it reports what actually flowed rather
# than what was commanded. Optional like the rest; see MEASUREMENT_SOURCES.
CONF_CHARGER_ENERGY_SENSOR = "charger_energy_sensor"

# How delivered energy is established, best source first. Each rung is used only
# if the ones above it are unconfigured or unusable, and the last one is the
# original behaviour, so an installation with none of these sensors is
# unaffected.
#
#   energy   - cumulative kWh meter, differenced between updates
#   power    - power sensor integrated over the interval
#   current  - per-phase currents summed x nominal voltage, integrated
#   commanded- the current we asked for, integrated (assumes it was delivered)
MEASUREMENT_SOURCES = ("energy", "power", "current", "commanded")

# Slot-selection preferences. Both default OFF, so the schedule is chosen exactly
# as it always has been — the N cheapest slots before departure, wherever they
# fall — unless the user opts in.
#
# CONF_CONTIGUOUS_CHARGING: pick the cheapest *unbroken run* of slots instead of
#   the cheapest individual ones. Costs a little more; charges in one stretch.
# CONF_PREFER_LATE_SLOTS: among slots that cost the same, take the later ones,
#   so the battery reaches a high state of charge near departure rather than
#   hours before it.
CONF_CONTIGUOUS_CHARGING = "contiguous_charging"
CONF_PREFER_LATE_SLOTS = "prefer_late_slots"

# CONF_DEPARTURE_MARGIN: plan to finish this many minutes before departure, so
#   time lost to load balancing (throttled or paused for house load) or an early
#   departure does not leave the car short. Falls back to the full window when
#   the margin would make the target unreachable. 0 keeps the old behaviour.
CONF_DEPARTURE_MARGIN = "departure_margin_minutes"
DEFAULT_DEPARTURE_MARGIN = 0

# CONF_CATCH_UP_PRICE: once house load has cost the session charging time, also
#   charge outside the planned slots whenever there is room under the fuse, as
#   long as the price is at most this many percent above the average of the
#   planned slots. 0 (the default) keeps charging strictly to the plan.
CONF_CATCH_UP_PRICE = "catch_up_price_percent"
DEFAULT_CATCH_UP_PRICE = 0

# Lost charging time, in full-power minutes, that makes a locked plan worth
# recalculating, and that marks a session as behind (which arms catch-up).
REPLAN_LOST_MINUTES = 15
CATCH_UP_LOST_MINUTES = 5
# Free capacity must last this long before a catch-up starts, so a gap between
# two compressor cycles does not turn into a start/stop on the driver's phone.
CATCH_UP_HEADROOM_SECONDS = 60
# A car that draws nothing for this long while offered current does not want
# any: it is full, or at its own limit. The session is then not behind.
CATCH_UP_DECLINED_SECONDS = 300

# Optional: a sensor reporting the charger's own session state (Zaptec's
# "charger mode", or the equivalent on another wallbox). It is the only way to
# see the car *asking* for a session, which is what a plugged-in car does when
# it wants to precondition the cabin from the grid rather than from the pack.
CONF_CHARGER_STATUS_SENSOR = "charger_status_sensor"

# Opt-in: when the plan has nothing left to deliver, grant current for as long
# as the car keeps asking for it, instead of holding the limiter at 0 A.
#
# Holding 0 A leaves the session suspended, which is exactly right *mid-plan* —
# it resumes in seconds without re-authorising. But after the target is met the
# hold continues for hours, and a car that then asks for a session (to run its
# cabin preconditioning off the grid) is refused and simply waits: it does not
# fall back to the battery, so the preconditioning never runs. Granting until
# the car stops asking hands that decision back to the car, which ends the
# session at its own charge limit.
CONF_IDLE_REQUEST_ASSIST = "idle_request_assist"
CONF_IDLE_ASSIST_MAX_MINUTES = "idle_assist_max_minutes"

# Charger states that mean "the car is asking for a session". Matched
# case-insensitively, and any state containing "request" also counts, so a
# wallbox with its own vocabulary still works.
CHARGER_REQUEST_STATES = (
    "connected_requesting",
    "awaiting_start",
    "requesting",
    "waiting_for_car",
)

# Charger states that mean current is actually flowing. An assist must survive
# the move from requesting to charging — cutting the grant the moment the car
# starts drawing is the bug this feature exists to fix.
CHARGER_ACTIVE_STATES = (
    "connected_charging",
    "charging",
)

# Nominal mains voltage, used only to turn currents into power when no power
# sensor is configured.
NOMINAL_VOLTAGE = 230.0

# Defaults
DEFAULT_NAME = "EV Optimizer"
DEFAULT_CAPACITY = 64.0
DEFAULT_MAX_FUSE = 20.0
DEFAULT_LOSS = 0.0  # Changed to 0% - will be learned
DEFAULT_CURRENCY = "SEK"
DEFAULT_DEPARTURE_TIME = "07:00"
DEFAULT_TARGET_SOC = 80
DEFAULT_PRICE_LIMIT_1 = 0.5
DEFAULT_TARGET_SOC_1 = 100
DEFAULT_PRICE_LIMIT_2 = 1.5
DEFAULT_TARGET_SOC_2 = 70
DEFAULT_MIN_SOC = 20

# Off by default: without a charger status sensor there is nothing to act on,
# and an installation that never configures either is unaffected.
DEFAULT_IDLE_REQUEST_ASSIST = False
# A ceiling per plugged-in session, so a car that asks in a loop cannot hold the
# charger open all night. Ten minutes of preconditioning plus the percent it
# costs fits comfortably inside the default.
DEFAULT_IDLE_ASSIST_MAX_MINUTES = 30
# How far above the planned target an assist may take the battery before it is
# withdrawn. The car normally stops itself at its own charge limit; this is the
# backstop for the case where that limit sits above the plan's target.
IDLE_ASSIST_SOC_OVERSHOOT = 1.0

# Load-balancing safety timing.
#
# The charger's own draw appears on the house meter one to three seconds
# before the charger integration reports it, so the first meter tick after a
# limiter write books the car's current as house load. Readings that predate
# the write are corrected from the meter's own change for this long.
STALE_CHARGER_READING_GRACE_SECONDS = 30
# Headroom below the floor pauses only once it has persisted this long, unless
# it is 0 A (the house alone is at the fuse). One extra meter tick at the floor
# is nothing to a fuse; a pause is a push notification on the driver's phone.
SAFETY_CUTOFF_CONFIRM_SECONDS = 5
# After a safety cutoff the pause is held at least this long so a resume can
# never follow within the next tick and re-run the same race.
SAFETY_CUTOFF_HOLD_SECONDS = 60
# The lowest current an EVSE can offer; below it the session must pause.
MIN_CHARGE_AMPS = 6

# Refresh Options
REFRESH_NEVER = "never"
REFRESH_30_MIN = "30_min"
REFRESH_1_HOUR = "1_hour"
REFRESH_2_HOURS = "2_hours"
REFRESH_3_HOURS = "3_hours"
REFRESH_4_HOURS = "4_hours"
REFRESH_AT_TARGET = "at_target"

# --- NEW CONSTANTS FOR ENTITIES ---
ENTITY_TARGET_SOC = "target_soc"
ENTITY_TARGET_OVERRIDE = "target_soc_override"

ENTITY_DEPARTURE_TIME = "departure_time"
ENTITY_DEPARTURE_OVERRIDE = "departure_override"

ENTITY_SMART_SWITCH = "smart_charging_active"
ENTITY_BUTTON_CLEAR_OVERRIDE = "clear_manual_override"

# Price/Cost Settings
ENTITY_PRICE_EXTRA_FEE = "price_extra_fee"
ENTITY_PRICE_VAT = "price_vat"

# Price Thresholds
ENTITY_PRICE_LIMIT_1 = "price_limit_1"
ENTITY_TARGET_SOC_1 = "target_soc_1"

ENTITY_PRICE_LIMIT_2 = "price_limit_2"
ENTITY_TARGET_SOC_2 = "target_soc_2"

ENTITY_MIN_SOC = "min_guaranteed_soc"

# Debug Simulation Fields
ENTITY_DEBUG_CURRENT_TIME = "debug_current_time"
ENTITY_DEBUG_DEPARTURE_TIME = "debug_departure_time"
ENTITY_DEBUG_CURRENT_SOC = "debug_current_soc"
ENTITY_DEBUG_TARGET_SOC = "debug_target_soc"

# Learning State Keys (for persistence)
LEARNING_CHARGER_LOSS = "learned_charger_loss"
LEARNING_CONFIDENCE = "loss_confidence_level"
LEARNING_SESSIONS = "loss_learning_sessions"  # Completed plug-in sessions
LEARNING_MEASUREMENTS = "loss_measurements"  # Efficiency measurements taken
LEARNING_LOCKED = "loss_locked"
LEARNING_HISTORY = "learning_history"
LEARNING_LAST_REFRESH = "last_refresh_time"
LEARNING_PRICE_ARRIVAL = "price_arrival_times"  # Track when tomorrow's prices arrive
LEARNING_MODEL_VERSION = "learning_model_version"

# Bumped whenever the meaning of the learned loss changes. A stored state from
# an older model is discarded rather than carried forward, because the number
# was fitted against a different estimator and is not comparable.
#
#   1 -> 2: the virtual SoC estimator used the loss from entry.data while the
#           planner used the learned value, so the loop adjusted a figure that
#           did not feed the quantity it measured and could never converge.
#   2 -> 3: an installation can move up the measurement chain — from commanded
#           current, or from per-phase current sensors, to a real kWh meter.
#           Everything learned before that (the charger loss, and the observed
#           charge power the planner sizes sessions on) was fitted against
#           whatever the old rung reported, so it is not comparable and must be
#           re-derived rather than carried across.
CURRENT_LEARNING_MODEL = 3

# Bounds for the learned loss. The figure absorbs every source of model error
# (charger loss, a mis-configured pack capacity, mains voltage away from 230 V,
# phase count), so a small negative correction is physically meaningful: it
# means the estimator under-predicts the car's real SoC gain.
MIN_LEARNED_LOSS = -10.0
MAX_LEARNED_LOSS = 30.0

# Observed charging power, learned so plans are sized on what this setup really
# delivers rather than on what the fuse would allow.
LEARNING_CHARGE_POWER = "typical_charge_power_kw"
LEARNING_POWER_SAMPLES = "charge_power_samples"

# Samples needed before the observed power is trusted over the fuse-derived
# estimate. At the 30 s update interval this is ~15 minutes of charging.
MIN_POWER_SAMPLES = 30

# Sanity bounds for the observed figure. Anything outside these says the sensor
# is lying rather than that the charger is unusual, so the fallback is used.
MIN_OBSERVED_POWER_KW = 1.0
MAX_OBSERVED_POWER_KW = 25.0

# Only sample while genuinely charging; below this the reading is a tail-off or
# a maintenance trickle and would drag the average down.
MIN_POWER_SAMPLE_KW = 1.0

# A measurement window must contain at least this much predicted SoC gain
# before it says anything about efficiency. Below it, sensor quantisation
# (the car reports whole percent) dominates the signal.
MIN_LEARNING_WINDOW_SOC = 3.0
