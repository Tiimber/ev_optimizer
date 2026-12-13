"""
Time lost to house load must be planned for again, and caught up when possible.

Seen live 2026-12-13: the plan was locked at 01:45, the house blocked most of
its quarters, and 9-17 A stood free from 02:00 to 03:15 while the charger
waited for its next slot at practically the same price. 60 % became 64 %, with
80 % as the target.

The night is replayed as a closed loop: a fake clock, a house load profile and
a car that draws what the limiter allows.
"""

import asyncio
import datetime as dt

import pytest

BASE = dt.datetime(2026, 12, 13, 1, 30)
CAPACITY = 64.0


class Clock:
    now = BASE


class FakeDateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        value = Clock.now
        return value.replace(tzinfo=tz) if tz else value


class State:
    def __init__(self, state, **attributes):
        self.state = str(state)
        self.attributes = attributes
        self.last_updated = self.last_reported = None


class Night:
    """One plugged-in night, ticked every 10 seconds."""

    def __init__(self, pkg_loader, monkeypatch, house, catch_up=10, prices=None,
                 soc=60.0, car_limit=80.0, sensors=True):
        self.mod = pkg_loader("coordinator")
        const = self.const = pkg_loader("const")
        # The loader re-executes modules, so patch the very namespaces this
        # coordinator calls into rather than whatever a fresh load returns.
        for namespace in (
            vars(self.mod),
            self.mod.generate_charging_plan.__globals__,
            self.mod.SessionManager.__init__.__globals__,
        ):
            monkeypatch.setitem(namespace, "datetime", FakeDateTime)
        Clock.now = BASE
        self.house, self.soc, self.car_limit = house, soc, car_limit
        self.reported = soc
        self.limiter = 0.0
        self.calls = []
        self.status_available = True
        # Cheapest quarters are the ones the real plan picked.
        default = [2.00] * 96
        for hhmm in ("01:45", "03:15", "03:30", "03:45", "04:30",
                     "04:45", "05:15", "05:30", "05:45", "06:00"):
            h, m = map(int, hhmm.split(":"))
            default[h * 4 + m // 15] = 1.95
        self.prices = prices or default
        night = self

        class States:
            def get(self, entity):
                return night.state(entity)

        class Services:
            def async_call(self, domain, service, payload, **kwargs):
                night.calls.append((domain, service, dict(payload)))
                if payload.get("entity_id") == "number.limiter":
                    night.limiter = float(payload["value"])
                return asyncio.sleep(0)

        hass = type("Hass", (), {})()
        hass.states, hass.services, hass.data = States(), Services(), {}
        hass.bus = type("B", (), {"async_fire": lambda self, *a, **k: None})()
        hass.config = type("C", (), {"path": lambda *a: "/tmp/ev_test"})()
        hass.async_add_executor_job = lambda f, *a: asyncio.sleep(0)
        hass.async_create_task = lambda coro, *a: coro.close()

        entry = type("E", (), {})()
        entry.entry_id = "test"
        entry.options = {}
        entry.data = {
            const.CONF_MAX_FUSE: 20.0,
            const.CONF_CHARGER_LOSS: 10.0,
            const.CONF_CAR_CAPACITY: CAPACITY,
            const.CONF_CURRENCY: "SEK",
            const.CONF_PRICE_SENSOR: "sensor.price",
            const.CONF_P1_L1: "sensor.p1",
            const.CONF_CAR_SOC_SENSOR: "sensor.soc",
            const.CONF_CAR_PLUGGED_SENSOR: "binary_sensor.plug",
            const.CONF_CAR_CHARGING_LEVEL_ENTITY: "number.car_limit",
            const.CONF_ZAPTEC_LIMITER: "number.limiter",
            const.CONF_ZAPTEC_SWITCH: "switch.charger",
            const.CONF_CHARGER_CURRENT_L1: "sensor.ch1",
            const.CONF_CATCH_UP_PRICE: catch_up,
            const.CONF_PREFER_LATE_SLOTS: True,
            const.CONF_DEPARTURE_MARGIN: 45,
        }
        if sensors:
            entry.data[const.CONF_CHARGER_POWER_SENSOR] = "sensor.power"
            entry.data[const.CONF_CHARGER_STATUS_SENSOR] = "sensor.status"

        c = self.coord = self.mod.EVSmartChargerCoordinator(hass, entry)
        c._startup_time = BASE - dt.timedelta(minutes=10)
        c._data_loaded = True
        c._save_data = lambda *a, **k: None
        c.snapshot_manager.capture_snapshot = lambda **k: asyncio.sleep(0)
        c._auto_generate_plan_image_if_needed = lambda *a, **k: asyncio.sleep(0)
        c.user_settings[const.ENTITY_DEPARTURE_TIME] = dt.time(7, 5)
        c.user_settings[const.ENTITY_TARGET_SOC] = 80
        c.user_settings[const.ENTITY_PRICE_LIMIT_1] = 0.1
        c.user_settings[const.ENTITY_PRICE_LIMIT_2] = 0.2
        c.learning_state[const.LEARNING_LOCKED] = True
        c.learning_state[const.LEARNING_CHARGE_POWER] = 5.0
        c.learning_state[const.LEARNING_POWER_SAMPLES] = 1000
        c._observe_charge_power = lambda data: None

    @property
    def amps(self):
        return self.limiter if self.limiter >= 6 and self.soc < self.car_limit else 0.0

    def state(self, entity):
        power = self.amps * 3 * 230
        if entity == "sensor.status":
            if not self.status_available:
                return State("unavailable")
            if power:
                return State("connected_charging")
            full = self.soc >= self.car_limit
            return State("connected_finished" if full else "connected_requesting")
        return {
            "sensor.price": State(1, today=self.prices, tomorrow=[], tomorrow_valid=False),
            "sensor.p1": State(self.house(Clock.now) + self.amps),
            "sensor.soc": State(self.reported),
            "binary_sensor.plug": State("on"),
            "sensor.ch1": State(self.amps),
            "sensor.power": State(power, unit_of_measurement="W"),
            "number.limiter": State(self.limiter, max=16.0),
        }.get(entity)

    def run(self, until, each=None):
        async def loop():
            while Clock.now < until:
                self.data = await self.coord._async_update_data()
                if each:
                    each(self)
                self.soc += self.amps * 3 * 230 / 1000 / 360 * 0.9 / CAPACITY * 100
                Clock.now += dt.timedelta(seconds=10)
        asyncio.run(loop())
        return self

    def log(self, text):
        return [m for m in self.coord.session_manager.action_log if text in m]


def at(h, m=0):
    return BASE.replace(hour=h, minute=m)


def sunday(now):
    """House load on L1 that night, roughly, in amps."""
    for start, end, amps in (
        (at(1, 30), at(2, 0), 14.5), (at(2, 0), at(3, 0), 6),
        (at(3, 0), at(3, 15), 8), (at(3, 15), at(4, 55), 15.3),
        (at(4, 55), at(5, 16), 2), (at(5, 16), at(6, 50), 15.6),
    ):
        if start <= now < end:
            return amps
    return 10


def quiet(now):
    return 2


def test_sunday_night_reaches_the_target(pkg_loader, monkeypatch):
    before = Night(pkg_loader, monkeypatch, sunday, catch_up=0).run(at(7))
    after = Night(pkg_loader, monkeypatch, sunday, catch_up=10).run(at(7))
    assert before.soc < 75
    assert after.soc >= 79.5
    assert after.log("Catching up")


def test_never_charges_past_the_target(pkg_loader, monkeypatch):
    # The car's own limit failed to take and sits at 100 %.
    night = Night(pkg_loader, monkeypatch, sunday, car_limit=100.0)
    seen = []
    night.run(at(7), each=lambda n: seen.append((n.soc, n.data["catch_up_active"])))
    assert max(soc for soc, catching in seen if catching) <= 80.5


def test_fuse_is_respected_while_catching_up(pkg_loader, monkeypatch):
    over = []

    def spiky(now):
        return 15.5 if now.minute % 20 >= 12 else 5

    def check(n):
        over.append(spiky(Clock.now) + n.amps > 20)

    night = Night(pkg_loader, monkeypatch, spiky).run(at(5), each=check)
    assert night.log("Catching up")
    run = longest = 0
    for flag in over:
        run = run + 1 if flag else 0
        longest = max(longest, run)
    assert longest <= 1  # ten seconds: the tick on which the load appears


def test_lost_time_unlocks_the_plan(pkg_loader, monkeypatch):
    plans = set()

    def note(n):
        plans.add(tuple(s["start"] for s in n.data["charging_schedule"] if s["active"]))

    night = Night(pkg_loader, monkeypatch, lambda now: 15.5, catch_up=0)
    night.run(at(4), each=note)
    assert night.log("Replanning")
    assert len(plans) > 1
    assert night.soc < 60.5


def test_off_by_default_keeps_to_the_plan(pkg_loader, monkeypatch):
    const = pkg_loader("const")
    assert const.DEFAULT_CATCH_UP_PRICE == 0
    night = Night(pkg_loader, monkeypatch, sunday, catch_up=0)
    night.run(at(3, 14), each=lambda n: None)
    assert not night.log("Catching up")


def test_undisturbed_night_is_unchanged(pkg_loader, monkeypatch):
    draws = []
    for pct in (0, 10):
        trace = []
        Night(pkg_loader, monkeypatch, quiet, catch_up=pct).run(
            at(7), each=lambda n: trace.append(n.amps))
        draws.append(trace)
    assert draws[0] == draws[1]


def test_expensive_quarter_is_not_used(pkg_loader, monkeypatch):
    prices = [3.0] * 96
    for q in (7, 13, 14, 15, 18, 19, 21, 22, 23, 24):
        prices[q] = 1.95
    night = Night(pkg_loader, monkeypatch, sunday, prices=prices).run(at(3, 14))
    assert night.coord._session_behind
    assert not night.log("Catching up")


def test_unreachable_charger_gets_no_catch_up(pkg_loader, monkeypatch):
    night = Night(pkg_loader, monkeypatch, sunday)
    night.status_available = False
    night.run(at(3, 14))
    assert not night.log("Catching up")


def test_throttled_slot_counts_as_partly_lost(pkg_loader, monkeypatch):
    # 13 A of house load leaves 6 A, 4.1 kW, where the plan counted on 10.
    night = Night(pkg_loader, monkeypatch, lambda now: 13, catch_up=0)
    night.coord.learning_state[night.const.LEARNING_CHARGE_POWER] = 10.0
    planned = []
    night.run(at(5), each=lambda n: planned.append(n.data["should_charge_now"]))
    minutes = sum(planned) / 6
    assert minutes > 10
    assert night.coord._session_lost_minutes == pytest.approx(minutes * 0.586, rel=0.1)


def test_without_power_sensors_only_pauses_count(pkg_loader, monkeypatch):
    night = Night(pkg_loader, monkeypatch, lambda now: 13, sensors=False)
    night.coord._read_charger_power_kw = lambda data: None
    night.run(at(5))
    assert night.soc > 61
    assert night.coord._session_lost_minutes < 1


def test_full_car_ends_the_catch_up(pkg_loader, monkeypatch):
    # The car stops at 62 % by itself, whatever the plan thinks.
    night = Night(pkg_loader, monkeypatch, sunday, car_limit=62.0).run(at(2, 50))
    assert night.log("Catching up")
    assert not night.coord._session_behind
    assert night.limiter == 0


def test_new_departure_day_clears_the_backlog(pkg_loader, monkeypatch):
    night = Night(pkg_loader, monkeypatch, sunday).run(at(2, 30))
    coord = night.coord
    assert coord._session_behind
    plan = {"plan_departure_time": "2026-12-14T07:05:00", "planned_target_soc": 80,
            "charging_summary": "", "charging_schedule": [], "should_charge_now": False}
    coord._apply_catch_up(dict(night.data), plan)
    assert not coord._session_behind
    assert coord._session_lost_minutes == 0


@pytest.mark.parametrize("price,pct,ok", [
    (2.1, 10, True), (2.3, 10, False), (2.0, 0, False),
])
def test_price_tolerance(pkg_loader, price, pct, ok):
    planner = pkg_loader("planner")

    def slot(minute, price, active):
        start = BASE.replace(minute=minute)
        return {"start": start.isoformat(), "price": price, "active": active,
                "end": (start + dt.timedelta(minutes=15)).isoformat()}

    schedule = [slot(30, price, False), slot(45, 2.0, True)]
    assert planner.catch_up_price_ok(schedule, BASE, pct) is ok


def test_price_tolerance_counts_fees_and_negative_prices(pkg_loader):
    planner = pkg_loader("planner")
    start = BASE.replace(minute=30)
    end = start + dt.timedelta(minutes=15)

    def schedule(now_price, planned):
        return [
            {"start": start.isoformat(), "end": end.isoformat(), "price": now_price, "active": False},
            {"start": end.isoformat(), "end": (end + dt.timedelta(minutes=15)).isoformat(),
             "price": planned, "active": True},
        ]
    # 0.05 against 0.01 is five times the spot price but +4 % of what is paid.
    assert planner.catch_up_price_ok(schedule(0.05, 0.01), BASE, 10, 1.0, 25.0)
    assert planner.catch_up_price_ok(schedule(-0.5, -0.5), BASE, 10)
    assert not planner.catch_up_price_ok(schedule(-0.2, -0.5), BASE, 10)
