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

## Home Assistant retest

The integrated run on both device types is recorded in the
[physical validation report](internal-schedule-control.md#physical-validation).
Use this procedure to repeat the test if needed.

Use the existing test copy of the HA integration and a non-critical Circle
with a known schedule. Confirm that you still have the original HACS
component backup for rollback. Pause HACS updates for this integration
and keep the same config entry and registries.

### Update the temporary dependency

On HA OS, run the following in a terminal with `jq` and access to `/config`.
Set `schedule_fix_commit` to the full 40-character corrected library
commit shown in the [library PR](https://github.com/blb4github/python-plugwise-usb/pull/1).
The direct archive reference selects that source even if the package version
matches the previous test build. The backup remains outside the component
directory.

```sh
schedule_fix_commit='REPLACE_WITH_REVIEWED_COMMIT'
schedule_manifest=/config/custom_components/plugwise_usb/manifest.json
schedule_manifest_backup=$(mktemp /config/plugwise-usb-test-manifest.XXXXXX)
schedule_manifest_stage=$(mktemp)
schedule_requirement="plugwise-usb @ https://github.com/blb4github/python-plugwise-usb/archive/${schedule_fix_commit}.zip"

printf '%s\n' "$schedule_fix_commit" | grep -Eq '^[0-9a-f]{40}$' &&
cp "$schedule_manifest" "$schedule_manifest_backup" &&
jq -e --arg requirement "$schedule_requirement" '
  if ([.requirements[] | select(startswith("plugwise-usb @ "))] | length) == 1
  then .requirements |= map(if startswith("plugwise-usb @ ") then $requirement else . end)
  else error("Expected one temporary plugwise-usb requirement")
  end
' "$schedule_manifest_backup" > "$schedule_manifest_stage" &&
cp "$schedule_manifest_stage" "$schedule_manifest" &&
printf 'Previous test manifest: %s\n' "$schedule_manifest_backup" &&
ha core restart
```

Check the HA log for installation of the pinned archive and normal setup.
If setup fails, restore the saved test manifest and restart Core. To
restore the original HACS component and public PyPI wheel, follow the
[HA integration rollback procedure](https://github.com/blb4github/plugwise_usb-beta/blob/fe5e6fbf2f94be5758a26a82fec0dbe135aff700/docs/internal-schedule-control.md#roll-back-to-hacs).

### Verify overlapping actions

1. Enable debug logging for `plugwise_usb`. On the chosen Circle, confirm that
   **Disable internal schedule** under **Configuration** returns `00E5`.
   Note the actual relay reading.
2. Start an enable followed promptly by a disable. To submit overlapping
   actions from HA, create a temporary script using the YAML below and
   substitute the two entity IDs of the same Circle. A short delay orders
   submission without waiting for the enable service call to complete.

   ```yaml
   sequence:
     - parallel:
         - action: button.press
           target:
             entity_id: button.replace_with_enable_entity
         - sequence:
             - delay:
                 milliseconds: 10
             - action: button.press
               target:
                 entity_id: button.replace_with_disable_entity
   mode: single
   ```

3. In the debug log, track writes of `CircleActivateScheduleRequest`
   (`0040`) and the matching node acknowledgements by sequence ID. Enable
   uses parameters `0101` and ACK `00E4`. Disable uses `0001` and ACK `00E5`.
   If enable retries, all enable writes and its final outcome must precede
   the later disable write. The enable's relay read, when its ACK arrives,
   also precedes that disable. Normal polls may appear anywhere between
   those messages. If the first transaction was already complete when
   disable was submitted, repeat with a shorter delay to exercise overlap.
4. If no retry occurs on hardware, record the confirmed order and the
   absence of a retry. The automated test covers the missing-ACK case.
   If a timeout does occur, record the retry order and verify that the
   later disable still completes. Compare the HA relay switch with the
   observed load. ACKs confirm actions, and the relay reading describes
   the relay. Neither is an independent schedule status read.
5. Finish with a confirmed disable (`00E5`). Disable debug logging and
   remove the temporary script. Redact local identifiers before sharing
   any logs.
