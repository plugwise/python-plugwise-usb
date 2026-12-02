# Internal schedule hardware test

Use one Circle with a known, previously programmed schedule and a non-critical
load such as a test lamp. Pick a schedule with an observable transition so you
can check switching independently of the USB messages. Enabling may switch the
relay immediately. Keep refrigeration, ventilation, pumps and networking
equipment out of this first test.

1. Disable the Plugwise USB integration in Home Assistant and stop any other
   software using the stick. Run the test on a host that can access the serial
   device exclusively.
2. Install this branch in an isolated Python 3.14 environment from the
   repository root. Copy the Python sample below to a local
   `test_internal_schedule.py` file.

   ```sh
   python3.14 -m venv .venv
   source .venv/bin/activate
   python -m pip install -e .
   ```

3. Run the sample without `--exercise` using the local serial port path and
   the MAC of the chosen Circle. Check that the reported model and initial
   relay reading match the test plug.

   ```sh
   python test_internal_schedule.py SERIAL_PORT NODE_MAC
   ```

4. Add `--exercise` to run disable, enable and final disable. Check for
   `00E5`, `00E4` and `00E5`, respectively. Compare each reported relay reading
   with the test lamp. During the enable observation window, note any immediate
   change and any transition at a known scheduled time. Enter an explicit
   observation duration in seconds if the next transition is later than the
   default 31-second window.

   ```sh
   python test_internal_schedule.py SERIAL_PORT NODE_MAC --exercise
   ```

5. Restart the sample without `--exercise`. Check that it reads the relay
   again with a new timestamp and issues no schedule action. This checks
   library reinitialization and relay readback. To assess schedule behavior
   separately, observe the test load through a known scheduled transition.
   Schedule persistence across a restart or power interruption of the
   Circle requires a separate device test.
6. Close the sample before re-enabling the Home Assistant integration.
   Record the firmware, ACK outcomes and relay observations. Redact MAC
   addresses, serial paths, device names and other local identifiers before
   sharing any logs. Repeat on a Circle+ only when its relay load is safe.

The sample prints an ACK code only after the API has validated the actual
reply. A stale relay timestamp means that no fresh observation was obtained.
If a command raises an error, record its state as **unconfirmed**. If the final
disable is unconfirmed, check the connection and rerun only disable on the
same node with `--disable-only`.

```python
import argparse
import asyncio

from plugwise_usb import Stick
from plugwise_usb.api import NodeFeature, PlugwiseNode


def show_relay(node: PlugwiseNode, label: str) -> None:
    relay = node.relay_state
    print(f"{label}: relay={relay.state}, observed={relay.timestamp}")


async def change_schedule(node: PlugwiseNode, enabled: bool) -> None:
    previous = node.relay_state.timestamp
    result = await node.set_schedule_enabled(enabled)
    ack = "00E4" if result else "00E5"
    print(f"Confirmed schedule enabled={result}, node ACK {ack}")
    show_relay(node, "After command")
    if node.relay_state.timestamp == previous:
        print("No fresh relay observation after this command")


async def run(
    port: str,
    mac: str,
    exercise: bool,
    disable_only: bool,
    observe_seconds: float,
) -> None:
    stick = Stick(port, cache_enabled=False)

    try:
        await stick.connect()
        await stick.initialize()
        await stick.discover_nodes(load=False)
        async with asyncio.timeout(60):
            while mac not in stick.nodes:
                await asyncio.sleep(0.5)
        node = stick.nodes[mac]
        await node.load()
        if not node.is_loaded or NodeFeature.SCHEDULE_CONTROL not in node.features:
            raise RuntimeError("The selected node does not support schedule control")

        initial_relay = node.relay_state
        if initial_relay.timestamp is None or initial_relay.state is None:
            raise RuntimeError("No initial relay observation")
        print(f"Test model {node.node_info.model}, firmware {node.node_info.firmware}")
        show_relay(node, "Initial")
        if exercise or disable_only:
            await change_schedule(node, False)
        if not exercise:
            return

        try:
            await change_schedule(node, True)
            previous = node.relay_state.timestamp
            await asyncio.sleep(max(31, observe_seconds))
            await node.get_state((NodeFeature.INFO,))
            show_relay(node, "After observation window")
            if node.relay_state.timestamp == previous:
                print("No fresh relay observation in this window")
        finally:
            await change_schedule(node, False)
    finally:
        if stick.is_connected:
            await stick.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("port")
    parser.add_argument("mac")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--exercise", action="store_true")
    mode.add_argument("--disable-only", action="store_true")
    parser.add_argument("--observe-seconds", type=float, default=31)
    args = parser.parse_args()
    asyncio.run(
        run(
            args.port,
            args.mac.upper(),
            args.exercise,
            args.disable_only,
            args.observe_seconds,
        )
    )
```
