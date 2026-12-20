"""Handle HA and externally issued KNX moves, with one timer per curtain."""
import asyncio
import logging
import voluptuous as vol
from homeassistant.core import callback
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.storage import Store
from homeassistant.components.knx.telegrams import SIGNAL_KNX_TELEGRAM
from .motion import Travel

DOMAIN = "curtain109"
_LOG = logging.getLogger(__name__)
seconds = vol.All(vol.Coerce(float), vol.Range(min=1, max=180))
CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: {
            vol.Required(str(i)): vol.ExactSequence([seconds, seconds])
            for i in range(65, 71)
        }
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass, config):
    store = Store(hass, 1, DOMAIN + ".positions")
    saved = await store.async_load() or {}
    loop = asyncio.get_running_loop()
    tracks = {}
    closing = False

    @callback
    def snapshot():
        return {
            k: dict(
                pos=t.motion.pos if not t.motion.direction else None,
                moving=bool(t.motion.direction),
                curve=t.motion.curve,
            )
            for k, t in tracks.items()
        }

    class Track:
        def __init__(self, k, seconds):
            self.k = k
            self.address = "2/0/" + k
            self.sensor = "sensor.ds109_estimate_" + k
            self.motion = Travel(*seconds, saved.get(k, {}).get("pos"))
            self.motion.curve = saved.get(k, {}).get("curve", [])
            self.job = None
            self.ticker = None
            self.revision = 0
            self.lock = asyncio.Lock()
            self.echo = {}
            self.request = 0
            self.ready_at = 0.0

        def publish(self):
            m = self.motion
            pos = m.at(loop.time())
            state = "unknown" if pos is None else str(round(pos))
            phase = {1: "opening", 2: "closing", 0: "idle"}[m.direction]
            hass.states.async_set(
                self.sensor,
                state,
                {
                    "unit_of_measurement": "%",
                    "phase": phase,
                    "estimated": True,
                    "target": m.target,
                },
            )
            if m.direction and not closing:
                self.ticker = loop.call_later(0.5, self.publish)

        def change(self, cmd, goal=None, finished=False):
            self.revision += 1
            if self.job:
                self.job.cancel()
            if self.ticker:
                self.ticker.cancel()
            m = self.motion
            if cmd:
                delay = m.start(cmd, loop.time(), goal)
                self.job = loop.call_later(delay, self.queue_finish, self.revision)
            else:
                if m.direction and (not finished or m.timed):
                    self.ready_at = loop.time() + 0.35
                m.stop(loop.time(), finished=finished)
            self.publish()
            store.async_delay_save(snapshot, 0.1)

        def queue_finish(self, version):
            hass.async_create_task(self.finish(version))

        async def finish(self, version):
            async with self.lock:
                if version != self.revision:
                    return
                if self.motion.timed:
                    try:
                        await self.send(0)
                    except Exception:
                        self.motion.pos = None
                        self.change(0)
                        _LOG.exception(
                            "Stop failed for %s, position unknown", self.address
                        )
                        return
                if version == self.revision:
                    self.change(0, finished=True)

        async def send(self, cmd):
            self.echo[cmd] = loop.time() + 0.55
            await hass.services.async_call(
                "knx", "send", dict(address=self.address, payload=[cmd]), blocking=True
            )

        async def move(self, goal, request=None):
            async with self.lock:
                if request is not None and (closing or request != self.request):
                    return
                try:
                    cmd = 0 if goal is None else self.motion.plan(goal, loop.time())
                except ValueError as err:
                    raise HomeAssistantError(str(err)) from err
                if goal is not None and cmd == 0 and not self.motion.direction:
                    self.publish()
                    return
                # Retarget the running motor without another identical KNX write.
                if cmd and cmd == self.motion.direction:
                    self.change(cmd, goal)
                    return
                if cmd and self.motion.direction:
                    # Never reverse a moving motor directly.
                    rev = self.revision
                    await self.send(0)
                    if rev != self.revision:
                        return
                    self.change(0)
                if cmd and self.ready_at > loop.time():
                    await asyncio.sleep(self.ready_at - loop.time())
                    if closing or request != self.request:
                        return
                    cmd = self.motion.plan(goal, loop.time())
                    if not cmd:
                        return
                rev = self.revision
                await self.send(cmd)
                if self.revision == rev:
                    self.change(cmd, goal)

    for k, seconds_pair in config[DOMAIN].items():
        t = tracks[k] = Track(k, seconds_pair)
        t.publish()

    @callback
    def message(telegram, d):
        if d["telegramtype"] != "GroupValueWrite" or d["direction"] != "Incoming":
            return
        addr = d["destination"]
        t = tracks.get(addr.split("/")[-1])
        if (
            not t
            or t.address != addr
            or not isinstance(d["payload"], (list, tuple))
            or len(d["payload"]) != 1
        ):
            return
        cmd = d["payload"][0]
        now = loop.time()
        if cmd not in (0, 1, 2) or t.echo.get(cmd, 0) > now:
            return
        t.echo = {cmd: now + 0.32}
        t.request += 1  # A physical control supersedes any pending slider value.
        t.change(cmd)

    async def control(call):
        t = tracks[call.data["channel"]]
        goal = call.data.get("position")
        t.request += 1
        request = t.request
        if goal is not None and not t.motion.direction:
            # A HomeKit slider may send several targets during one gesture.
            # Stop immediately on explicit stop. Sample position AFTER the wait.
            await asyncio.sleep(0.25)
        if not closing and request == t.request:
            await t.move(goal, request)

    async def sync_position(call):
        """Correct drift without moving the motor or changing the travel curve."""
        t = tracks[call.data["channel"]]
        async with t.lock:
            if t.motion.direction:
                raise HomeAssistantError("请先停止窗帘再校正位置")
            t.request += 1
            t.motion.pos = call.data["observed"]
            t.publish()
            await store.async_save(snapshot())

    hass.services.async_register(
        DOMAIN,
        "sync_position",
        sync_position,
        schema=vol.Schema(
            {
                vol.Required("channel"): vol.In(list(tracks)),
                vol.Required("observed"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=100)
                ),
            }
        ),
    )

    async def calibrate(call):
        t = tracks[call.data["channel"]]
        async with t.lock:
            m = t.motion
            if m.direction or m.pos is None or not 0 < m.pos < 100:
                raise HomeAssistantError("请先将窗帘停在中间位置")
            f = m.fraction(m.pos)
            observed = call.data["observed"]
            points = sorted(
                [(x, y) for x, y in m.curve if abs(x - f) > 0.01] + [(f, observed)]
            )
            if any(b >= d for (a, b), (c, d) in zip(points, points[1:])):
                raise HomeAssistantError("标定点顺序不符，请先校准端点")
            m.curve = points
            m.pos = observed
            t.publish()
            await store.async_save(snapshot())

    hass.services.async_register(
        DOMAIN,
        "calibrate",
        calibrate,
        schema=vol.Schema(
            {
                vol.Required("channel"): vol.In(list(tracks)),
                vol.Required("observed"): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=99)
                ),
            }
        ),
    )

    async def shutdown(event):
        nonlocal closing
        closing = True
        for t in tracks.values():
            if t.motion.timed:
                try:
                    await t.move(None)
                except Exception:
                    _LOG.warning("Failed to stop %s on shutdown", t.address)
            if t.job:
                t.job.cancel()
            if t.ticker:
                t.ticker.cancel()
        await store.async_save(snapshot())

    async_dispatcher_connect(hass, SIGNAL_KNX_TELEGRAM, message)
    hass.services.async_register(
        DOMAIN,
        "move",
        control,
        schema=vol.Schema(
            {
                vol.Required("channel"): vol.In(list(tracks)),
                vol.Optional("position"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=100)
                ),
            }
        ),
    )
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown)
    return True
