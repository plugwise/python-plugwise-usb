# Internal schedule control

A schedule previously saved with Plugwise Source caused unwanted autonomous
relay switching. The Home Assistant relay control and relay lock offered no
way to disable the internal schedule. On 1 December 2026, the SevenW reference
implementation confirmed the disable protocol on all 19 reachable devices
(18 Circles and one Circle+). Seven disconnected devices were left untouched.
Those ACKs do not establish which devices previously had an active schedule.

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

On 2 December 2026, the original Home Assistant test on Core 2026.11.3
produced this order on one Circle:

| Send time (CET) | Action       | Result                        |
| --------------- | ------------ | ----------------------------- |
| 14:47:39.349    | Disable      | ACK `00E5`                    |
| 14:47:44.465    | Enable       | No node ACK within 15 seconds |
| 14:47:49.831    | Disable      | ACK `00E5`                    |
| 14:47:59.468    | Enable retry | ACK `00E4`                    |

The later disable had already been confirmed when the earlier enable retry
succeeded. A separate final disable subsequently returned `00E5`.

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

## Physical validation

The standalone Python 3.14.10 test on one Circle at commit `ce74037` confirmed
disable, enable and disable with a fresh relay observation after every
command. The library then reinitialized and read the relay again.

The 2 December 2026 integrated retest used Home Assistant OS (amd64),
Core 2026.11.3, HA integration 0.59.4 at
`fe5e6fbf2f94be5758a26a82fec0dbe135aff700` and the corrected library at
`07e3cf3d8c38a798e6d71eac3e5c8b5053aaa020`. The library fix was in the
dependency only. All commands below were confirmed on the first attempt.

| Circle action | Sequence | Node ACK | ACK latency |
| ------------- | -------- | -------- | ----------: |
| Enable        | `51F9`   | `00E4`   |       70 ms |
| Disable       | `51FC`   | `00E5`   |       58 ms |
| Enable        | `5200`   | `00E4`   |       67 ms |
| Disable       | `5204`   | `00E5`   |    1,622 ms |
| Enable        | `520B`   | `00E4`   |       74 ms |
| Disable       | `520F`   | `00E5`   |       43 ms |

The Circle returned six fresh node information replies, all reporting relay
ON. After the slow fourth ACK, the next schedule write followed the node
information reply by 3 ms. A duplicate ACK for `5204` did not disturb the
observed order.

The Circle+ confirmed five enable and seven disable actions with ACKs in
34–94 ms. Eleven fresh node information replies were captured, all
reporting relay ON. The final relay read started before logging ended.
Its reply was not captured. One duplicate ACK did not disturb the observed
order.

Both devices ended with a confirmed disable. Combined results were
8/8 enable ACKs, 10/10 disable ACKs and 17/18 relay readbacks captured.

### Home Assistant restart

The available startup trace showed 24 discovered nodes loaded and
`nodes_not_loaded=()`. It contained no schedule requests, schedule ACKs
or recurring `SCHEDULE_CONTROL` status-polling messages. Capture began
after startup had already started. Regular traffic afterward contained
actual replies from all 19 known-active devices (18 Circles and one Circle+).
The loaded-node count includes discovery or cache state. Code inspection
and the integration lifecycle tests also confirm that the buttons do not
send schedule commands during setup or ordinary polling.

### Validation limits

- There were no schedule timeouts or retries in the corrected hardware
  retest. The simulated serial regression test covers the original retry race.
- Wire order was correct. The trace did not include separate timestamps for
  all HA service calls, so it cannot independently establish whether actions
  overlapped.
- ACKs confirm actions. Relay samples describe the relay at the time of the
  read and cannot rule out brief changes between reads. No autonomous
  transition at a known scheduled time was observed.
- Persistence of schedule state across a device power cycle was not
  independently established.
- The status-readback findings apply to the reviewed messages and tested
  hardware and firmware. Other commands or firmware may provide readback.

## Home Assistant integration

The HA integration implements **Enable internal schedule** and
**Disable internal schedule** as configuration buttons gated by
`NodeFeature.SCHEDULE_CONTROL`. It publishes a fresh relay observation when
the library obtains one, without sending a second USB query. The companion
integration uses a separate upstream PR after this API is available on PyPI.
See the [hardware test and HA dependency update](internal-schedule-hardware-test.md#home-assistant-retest).

## References

- [Upstream feature request and field observations](https://github.com/plugwise/python-plugwise-usb/issues/516)
- [SevenW API](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/api.py) and [protocol](https://github.com/SevenW/Plugwise-2-py/blob/a25d48dcb5c2cc625b2237bd23f1de2e3a08c960/plugwise/protocol.py)
- [cyberjunky implementation](https://github.com/cyberjunky/python-plugwise/tree/51345bda48264337094f016cfd3cffc66ae48c3d/plugwise)
- [Legacy USB protocol framing](https://maartendamen.com/plugwise-protocol-unleashed-part-1-introduction/) and [clock response observations](https://roheve.wordpress.com/2011/07/03/plugwise-protocol-analysis-part-5-datetime/)
- [Official Plugwise documentation](https://docs.plugwise.com/)
- [Beta configuration buttons](https://github.com/plugwise/plugwise_usb-beta/blob/20c75b93963ac294814e08ae9e7a2037067fca18/custom_components/plugwise_usb/button.py)
