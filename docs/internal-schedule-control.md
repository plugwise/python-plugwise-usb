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

## Ordering concurrent actions

On 2 December 2026, the Home Assistant test on Core 2026.11.3 sent
disable, enable and disable to the same Circle. The first disable returned
`00E5`. The enable received no node reply within 15 seconds. The second
disable returned `00E5` before the enable retry received `00E4`. A separate
final disable subsequently returned `00E5`.

The USB send queue serializes each write through stick acceptance. While
one caller waits for a node reply, other requests can be sent. A timeout
allows that caller to enqueue another attempt, so the queue on its own
cannot preserve the order of whole schedule actions.

Each node now holds a lock until its schedule transaction finishes. The
lock covers all attempts, ACK validation and the best-effort relay refresh.
If a caller cancels while waiting for the lock, its action is dropped.
After acquisition, the transaction finishes before cancellation is
propagated. That lets the queue complete its writes and remove reply
subscriptions normally, even if cancellation is requested more than once.
The cancelled caller can wait through the remaining request timeouts and
relay refresh. Other nodes and regular polling still use the USB queue
independently. A poll containing only the action capability returns cached
availability without asking the device for a schedule state.

The simulated serial regression test
`test_schedule_retry_precedes_later_disable` reproduced the field order
against the original implementation. The corrected order is first
disable, enable attempt, enable retry and second disable. Additional cases
cover final timeout, cancellation before and after a transaction starts,
a relay refresh in progress, independent nodes and polling on the same
stick. The library sends the next action after processing any accepted
ACK for the preceding action. A late reply to an expired attempt may still
arrive. An unacknowledged attempt may have reached the device, and a
confirmed command still does not provide independent schedule readback.
The corrected implementation awaits a physical retest.
See the [Home Assistant retest procedure](internal-schedule-hardware-test.md#home-assistant-retest).

## Schedule status research

Source review and physical tests did not establish a reliable read-only way to
determine whether an existing schedule is currently enabled.

| Candidate                                     | What the sources establish                                                                                                                                                                                             |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0023` / `0024` node information              | The supported Circle parser exposes the current relay position, clock/log information, hardware and firmware. The protocol 2.3 `state_mask` is undefined in upstream and no reviewed source identifies a schedule bit. |
| `003E` / `003F` read clock                    | SevenW parses the last four characters of the payload as `scheduleCRC`. It stayed constant across enable and disable in both physical test runs.                                                                       |
| `003B` / `003D` get schedule                  | Upstream notes these IDs in TODOs, with no request layout or response decoder. The notes do not identify an enabled flag.                                                                                              |
| `005F` / `0060` node features and other reads | The existing feature decoder has no live schedule-enabled field. The power log reads and relay power-up configuration report other data.                                                                               |
| `0040` and SevenW's `schedule_state`          | `00E4` and `00E5` acknowledge writes. SevenW sets `schedule_state` in software from defaults and commands. It does not retrieve the flag from hardware.                                                                |

The older cyberjunky implementation has no schedule status read. The published
Plugwise Hub API and Zigbee cluster documentation do not specify a readback for
the legacy USB serial operation. An undocumented firmware bit remains possible.
This library exposes only the action capability and does not store or synthesize
an enabled state. Schedule content or checksum, current relay position and the
last acknowledged operation each answer a different question.

### Physical protocol tests on 2 December 2026

Two complete SevenW/Plugwise-2-py test runs used a Circle with hardware
version `653907014026`, firmware dated 27 June 2011 and node type `02`. All
four enable requests received `00E4`. All six disable requests received
`00E5`, including the final disable.

Both runs together returned 36 Node Information responses (`0024`) and 36
Clock Information responses (`003F`). Comparing the full response payloads
showed no reproducible change associated with either command. The relay
reported ON throughout. The clock response's `scheduleCRC` stayed at
`0x457A` and its unknown byte stayed at `0x01`. The remaining field changes
tracked the clock. The Node Information response had no additional
unidentified payload bytes. The device clock was incorrect in the first
run and correct in the second. Both runs gave the same result for status
readback.

## Physical validation of the Python API

The [hardware test procedure](internal-schedule-hardware-test.md) passed on
the same Circle on 2 December 2026 with Python 3.14.10 in an isolated
environment. The tested implementation was commit
`ce74037ce1b4651435814826f3584968343c0c2c`.

| Step                          | Result     | Relay | Observation time (UTC) |
| ----------------------------- | ---------- | ----- | ---------------------- |
| Initial discovery and read    | OK         | ON    | 13:10:02.175052        |
| Initial read in exercise mode | OK         | ON    | 13:11:02.872271        |
| Disable                       | ACK `00E5` | ON    | 13:11:03.256687        |
| Enable                        | ACK `00E4` | ON    | 13:11:03.391642        |
| Read after 31 seconds         | OK         | ON    | 13:11:34.445279        |
| Final disable                 | ACK `00E5` | ON    | 13:11:34.605738        |
| Library restart and read      | OK         | ON    | 13:12:57.874201        |

The run confirmed communication with the physical USB stick, hardware and
firmware identification, `NodeFeature.SCHEDULE_CONTROL`, validation of both
command ACKs and a fresh relay observation after every schedule action. The
library successfully reinitialized and read the relay again. Warnings about
unreachable nodes during discovery did not interrupt the test. The
`Connection lost` message appeared when the connection closed.

### Validation limits

- The new API has been physically tested on one Circle. On 1 December
  2026, the SevenW reference implementation received `00E5` from 18 Circles
  and one Circle+. Relay observations before and after the operation matched
  for all 19 devices. Physical testing of the new API on Circle+ is pending.
- No autonomous relay transition at a known scheduled time was observed.
- The library restart verified reinitialization and a fresh relay reading
  only. Schedule status across a restart or power interruption of the Circle
  itself remains unverified.
- Other firmware versions or undocumented commands may support reliable
  readback. The payload comparison applies to the tested firmware and the
  two responses examined.

## Home Assistant follow-up

Variant B defines two `ButtonEntity` actions for `plugwise_usb-beta`.
**Enable internal schedule** and **Disable internal schedule** both use
`EntityCategory.CONFIG` and are gated by `NodeFeature.SCHEDULE_CONTROL`.
The buttons expose actions without an optimistic switch, synthetic state
or status cache. A future HA action can request a coordinator update to
show any newly observed relay position. The HA implementation is a
separate change.

## References

- [Upstream feature request and field observations](https://github.com/plugwise/python-plugwise-usb/issues/516)
- [SevenW API](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/api.py) and [protocol](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/protocol.py)
- [cyberjunky implementation](https://github.com/cyberjunky/python-plugwise/tree/51345bda48264337094f016cfd3cffc66ae48c3d/plugwise)
- [Legacy USB protocol framing](https://maartendamen.com/plugwise-protocol-unleashed-part-1-introduction/) and [clock response observations](https://roheve.wordpress.com/2011/07/03/plugwise-protocol-analysis-part-5-datetime/)
- [Official Plugwise documentation](https://docs.plugwise.com/)
- [Beta configuration buttons](https://github.com/plugwise/plugwise_usb-beta/blob/20c75b93963ac294814e08ae9e7a2037067fca18/custom_components/plugwise_usb/button.py)
