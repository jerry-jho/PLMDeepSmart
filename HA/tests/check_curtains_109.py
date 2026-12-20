"""Run from HA/ with PYTHONPATH=. python tests/check_curtains_109.py in the HA venv."""
import asyncio
import json
import tempfile
import yaml
from pathlib import Path
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from custom_components import curtain109 as c


async def main():
    for start, goal, direction in [(99, 100, 1), (1, 0, 2), (None, 100, 1)]:
        m = c.Travel(13.8, 14.5, start)
        assert m.start(direction, 0, goal) == (13.8 if direction == 1 else 14.5)
        m.stop(15, finished=True)
        assert m.pos == goal
    conf = {str(k): [13.8, 13.8] for k in range(65, 71)}
    covers = yaml.safe_load(Path("curtains_109.yaml").read_text())[0]["cover"]
    knx = yaml.safe_load(Path("KNX_109.yaml").read_text())
    assert len(covers) == 6
    for k, cv in enumerate(covers, 65):
        assert all(
            cv[n][0]["data"]["channel"] == str(k)
            for n in ("open_cover", "close_cover", "stop_cover", "set_cover_position")
        )
        assert any(
            x["name"] == f"curtain_cmd_{k}" and x["state_address"] == f"2/0/{k}"
            for x in knx["sensor"]
        )
    with tempfile.TemporaryDirectory() as d:
        h = HomeAssistant(d)
        writes = []

        async def send(call):
            writes.append(
                (call.data["address"], call.data["payload"][0], h.loop.time())
            )

        h.services.async_register("knx", "send", send)
        await Store(h, 1, "curtain109.positions").async_save({"68": {"pos": 50}})
        await c.async_setup(h, c.CONFIG_SCHEMA({"curtain109": conf}))

        async def move(p):
            await h.services.async_call(
                "curtain109",
                "move",
                {"channel": "68", **({} if p is None else {"position": p})},
                blocking=True,
            )

        def get():
            return h.states.get("sensor.ds109_estimate_68")

        assert get().state == "50" and not writes
        await asyncio.gather(move(100), move(10), move(90))
        assert [x[1] for x in writes] == [1] and get().attributes["target"] == 90
        await asyncio.sleep(5.8)
        assert get().state == "90" and [x[1] for x in writes] == [1, 0]
        print("50 to 90:", writes[1][2] - writes[0][2])
        assert abs(writes[1][2] - writes[0][2] - 5.52) < 0.15
        await move(20)
        await asyncio.sleep(0.4)
        await move(50)
        assert [x[1] for x in writes] == [1, 0, 2]
        await move(99)
        assert [x[1] for x in writes] == [1, 0, 2, 0, 1] and writes[-1][2] - writes[-2][
            2
        ] >= 0.34
        await move(None)
        n = len(writes)
        await asyncio.gather(move(100), move(None))
        assert len(writes) == n + 1 and writes[-1][1] == 0
        await asyncio.sleep(0.45)
        data = json.loads(Path(d, ".storage/curtain109.positions").read_text())["data"]
        assert round(data["68"]["pos"]) == int(get().state)
        assert all(x[0] == "2/0/68" for x in writes)
        n = len(writes)
        await h.services.async_call(
            "curtain109",
            "sync_position",
            {"channel": "68", "observed": 40},
            blocking=True,
        )
        assert get().state == "40" and len(writes) == n
        print(
            "PASS: mapping, restore, slider, retarget, reverse, stop, persistence, sync"
        )


asyncio.run(main())
