# Internal schedule control

On a loaded Circle or Circle+ that advertises `NodeFeature.SCHEDULE_CONTROL`,
call `await node.set_schedule_enabled(True)` to enable the existing schedule or
`await node.set_schedule_enabled(False)` to disable it. The return value is the
requested boolean after the matching node acknowledgement. An unconfirmed
operation raises an error. A timeout leaves the outcome unknown because the
node may have acted before its acknowledgement was lost.

The capability uses the existing hardware identification and firmware
capability table. It requires an identified Circle or Circle+ with a known
firmware range that includes protocol 2.0. Stealth and Stealth+ are excluded,
including Stealth models that share the Circle+ coordinator node type.

| Action  | Request | Parameters after MAC | Node ACK |
| ------- | ------- | -------------------- | -------- |
| Enable  | `0040`  | `0101`               | `00E4`   |
| Disable | `0040`  | `0001`               | `00E5`   |

The stick's `00C1` acceptance establishes the transaction sequence. The
existing receiver matches the node response by sequence, MAC and message ID.
The API then checks the specific ACK code.

The action leaves the schedule contents and relay lock alone. A running
schedule can switch the relay autonomously, potentially as soon as it is
enabled. Following either acknowledgement, the library makes one best-effort
`0023` node information request. Its `0024` reply updates the actual relay
reading through the normal relay state and subscriber path. If the read fails,
the schedule ACK still stands and the existing relay observation keeps its
original timestamp. Later node information reads can detect subsequent changes.
The existing relay lock blocks software relay commands. Its effect on autonomous
schedules is unverified.

## Schedule status research

The reviewed sources did not establish a reliable read-only way to determine
whether an existing schedule is currently enabled.

| Candidate                                     | What the sources establish                                                                                                                                                                                             |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0023` / `0024` node information              | The supported Circle parser exposes the current relay position, clock/log information, hardware and firmware. The protocol 2.3 `state_mask` is undefined in upstream and no reviewed source identifies a schedule bit. |
| `003E` / `003F` read clock                    | SevenW parses the last four characters of the clock payload as `scheduleCRC`. This is evidence of a schedule checksum field. Its behavior across enable/disable, with the same contents, is unverified.                |
| `003B` / `003D` get schedule                  | Upstream notes these IDs in TODOs, with no request layout or response decoder. The notes do not identify an enabled flag.                                                                                              |
| `005F` / `0060` node features and other reads | The existing feature decoder has no live schedule-enabled field. The power log reads and relay power-up configuration report other data.                                                                               |
| `0040` and SevenW's `schedule_state`          | `00E4` and `00E5` acknowledge writes. SevenW sets `schedule_state` in software from defaults and commands. It does not retrieve the flag from hardware.                                                                |

The older cyberjunky implementation has no schedule status read. The published
Plugwise Hub API and Zigbee cluster documentation do not specify a readback for
the legacy USB serial operation. An undocumented firmware bit remains possible.
This library exposes only the action capability and does not store or synthesize
an enabled state. Schedule content or checksum, current relay position and the
last acknowledged operation each answer a different question.

For a future change in `plugwise_usb-beta`, use two buttons gated on
`NodeFeature.SCHEDULE_CONTROL`: **Enable internal schedule** and
**Disable internal schedule**. Use `EntityCategory.CONFIG` for both. If a
validated hardware getter becomes available, a configuration switch can display
its state. The beta coordinator reads the library's relay state. A future HA
action can request a coordinator update after the command to display any newly
observed relay position.

## References and validation

- [Upstream feature request and field observations](https://github.com/plugwise/python-plugwise-usb/issues/516)
- [SevenW API](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/api.py) and [protocol](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/protocol.py)
- [cyberjunky implementation](https://github.com/cyberjunky/python-plugwise/tree/51345bda48264337094f016cfd3cffc66ae48c3d/plugwise)
- [Legacy USB protocol framing](https://maartendamen.com/plugwise-protocol-unleashed-part-1-introduction/) and [clock response observations](https://roheve.wordpress.com/2011/07/03/plugwise-protocol-analysis-part-5-datetime/)
- [Official Plugwise documentation](https://docs.plugwise.com/)
- [Beta configuration buttons](https://github.com/plugwise/plugwise_usb-beta/blob/20c75b93963ac294814e08ae9e7a2037067fca18/custom_components/plugwise_usb/button.py)

On 1 December 2026, the SevenW reference implementation received `00E5` from
18 Circles and one Circle+. Relay observations before and after the operation
matched for all 19 devices. The reference test used Python 3.14.10. Physical
tests of this implementation and of the enable operation are pending. See the
[hardware test procedure](internal-schedule-hardware-test.md).
