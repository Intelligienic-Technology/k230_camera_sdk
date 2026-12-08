# AIUVC USB settings protocol v1

The K230 AI camera advertises a UVC Extension Unit with GUID
`3cb7b1a4-2f78-4e6c-9b8c-54aa8371ce20`, descriptor unit ID 4 and control
selector 1. Locate the unit on the selected video device. Use the extension
node's property with this GUID and selector on Windows, or `UVCIOC_CTRL_QUERY`
on Linux. The device accepts one fixed-size 60-byte `SET_CUR` request and
caches its 60-byte response for `GET_CUR`. Serialize request-response pairs on
each camera. Verify the response version, opcode and transaction ID before
consuming it. The unit operates while video or JPEG metadata output is off.
Firmware without the unit still supports ordinary MJPEG capture.

## Byte layout

| Offset | Size | Meaning |
| --- | --- | --- |
| 0 | 1 | Protocol version, 1 |
| 1 | 1 | Opcode, 1 through 7 |
| 2 | 1 | Request 0. Reply 0 success, 1 error, 2 operation pending |
| 3 | 1 | Number of payload bytes, 0 through 48 |
| 4 | 4 | Nonzero client-chosen transaction ID, little-endian |
| 8 | 2 | Byte offset in a document, little-endian |
| 10 | 2 | Total document length in bytes, little-endian |
| 12 | 48 | Payload followed by zero padding |

Use random nonzero IDs for new transactions. Use the same ID for every page
or stage/apply/status step of one transaction. Set unused fields and padding
to zero. Read errors contain a short printable English diagnostic. A pending
reply has no payload. Error diagnostics fit in one packet and may be shortened.

## Operations

| Opcode | Request | Reply |
| --- | --- | --- |
| 1 Capabilities | Empty, cursor offset | Paged JSON object with integer `version`, a `session` UUID unique to this camera process, boolean `confirmed`, and, on newer firmware, integer `config_schema_version` and string `firmware_version` |
| 2 Catalog | Empty, cursor offset | Paged JSON array of installed `{"model":"…","label_set_id":"…","classes":["…"]}` entries. Label order is class ID order. |
| 3 Active | Empty, cursor offset | Paged JSON object with the six editable settings, including the last accepted configuration when confirmation is lost |
| 4 Stage | One fragment of a complete UTF-8 settings JSON, offset and total | Empty acknowledgement |
| 5 Apply | Empty, staged document's ID | Pending while the camera validates, activates and checks the worker |
| 6 Save | Empty, fresh ID | Pending while the camera atomically replaces its startup configuration |
| 7 Status | Empty, Apply or Save ID | Pending, success, or error for that operation |

For a read, send offset zero and total zero. Append precisely the indicated
payload bytes. Advance by the number received and repeat with the same ID
and total zero until the reply's offset plus payload size equals its total.
Decode JSON after assembling all bytes. A multibyte character can straddle a
page. The camera snapshots a response at offset zero. Another first-page
request can replace that cursor; restart from zero on a cursor error.
Documents in read replies can contain up to 65,535 bytes.

For Apply, send up to 16,384 bytes as consecutive nonempty Stage fragments.
Every fragment carries the same ID and total. Starting at offset zero opens
a fresh staging buffer. Immediately repeated identical fragments are safe.
After the final acknowledgement, issue Apply. The draft must contain
`model`, `classes`, `confidence_threshold`, `ai_enabled`, `overlay_enabled`
and `metadata_enabled`. Types and validation match the board configuration.
An empty class list selects no classes. Use the string `"all"` for all classes.
When the camera advertises `config_schema_version: 1`, a client can include
`"schema_version": 1` in Stage. Omit that field for cameras that do not
advertise schema support. The USB protocol version and the settings schema
version track separate contracts.

Poll Status at about 100 ms intervals until the pending reply changes.
Changing model, confidence threshold, class filter or AI enablement can restart
the inference worker. Loading and recovery can each take up to 30 seconds,
plus worker shutdown time. The camera continues processing an accepted operation
even if the host stops polling. A successful Apply confirms initialization,
including an explicitly disabled AI worker. The scene can contain zero
detections. If Apply fails, the camera reinstates the previous settings and
checks worker readiness before sending the terminal error. A failed rollback
is reported explicitly and disables Save until another successful Apply.
Read Capabilities along with Active to check confirmation, including after an
operation completes. `confirmed` is false during model initialization and Apply
or rollback, and remains false after failed rollback or worker failure. When
confirmation is lost, clients can reapply the settings returned by Active or
apply a different configuration.

Save operates on the current confirmed configuration. It does not consume a
staged document. The service writes its startup file, normally
`/etc/k230/aiuvc.json`, using a temporary file in the same directory and
atomic replacement. Applying alone leaves the startup file untouched.
The startup file includes `"schema_version": 1` on schema-aware firmware.
One mutation can be pending at a time. The camera remembers the most recent
operation and accepts duplicate Apply/Save requests with its ID, which lets
a client recover a lost acknowledgement. Read back Active after an operation.
Coordinate different controlling applications so another writer cannot
replace their stage, cursor, or last operation. The session UUID changes when
the camera process restarts. Confirm device selection before writing after an
identity change.

## Live check

Start on the selected camera with AI and embedded metadata enabled. Apply
`overlay_enabled=false`, observe a detection whose JPEG reports
`overlay_drawn=false`, and toggle host boxes on the same preview. Change a
setting, apply it, and restart the camera to verify the previous saved value
returns. Repeat using Save and verify the newly saved value returns. Run on
both target host operating systems and check that disabling metadata leaves
the USB settings panel responsive.
