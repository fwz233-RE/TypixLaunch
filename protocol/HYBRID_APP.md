# Hybrid application wire contract

All integers are little endian. USB v1 framing, sequence, epoch, bounded payload,
and error rules remain unchanged. APP is channel 7; TERMINAL CLOSED is type 23.

The supported APP types are:

- 112–121: list, open, opened, stop, stopped, claim, claimed, release, released.
- 124–127: icon request/data and shared brightness/volume controls.
- 133–136: display yield, yielded, capability query, and capability response.

The old native UI, power/wake, AI, translation, and notes application types are
retired and are not emitted by the current firmware or host.

`APP_LIST_REQUEST` has an empty payload and a unique nonzero request session.
Each `APP_LIST` record contains version 1, generation, total, index, mode,
icon, geometry, and bounded ASCII/UTF-8 identifier and title fields. The host
publishes only trusted reviewed desktop records. The ESP stages a complete
snapshot before replacing the previous one. At most 128 entries are allowed.

`APP_OPEN` contains generation, columns, rows, identifier length, and identifier.
The host validates the current generation and reviewed launch vector. `APP_OPENED`
echoes the complete request after the graphical output or shell is ready. Only
one application session may be active, and a new session waits for the prior
STOP or RELEASE acknowledgement.

Identity payloads for STOP, STOPPED, CLAIM, CLAIMED, RELEASE, and RELEASED are
`generation:u32, id_len:u8, id`. The session, generation, and identifier must
match. Explicit STOP/RELEASE terminates and verifies the application lifetime
before acknowledging. Delayed duplicate acknowledgements cannot affect a newer
session.

`DISPLAY_CAPS_QUERY` and `DISPLAY_CAPS` use session zero and a one-byte version
value of 1. A display handoff payload is the normal identity followed by a
nonzero little-endian `handoff_id:u32`.

`DISPLAY_YIELD` asks Linux to release keyboard and Goodix ownership while the
compositor, application, runtime, and background work remain alive.
`DISPLAY_YIELDED` echoes the same identity and handoff ID after verified input
detach. A repeated request with the same ID is idempotent.

A reclaim `DISPLAY_CLAIM` and `DISPLAY_CLAIMED` echo the same identity and
handoff ID. Initial claim before the first yield uses the identity alone. A
claim only rebinds input to the retained session; it never starts a second
compositor or freezes the Linux session. Wrong epoch, session, identity, or
handoff values are ignored or rejected without stopping the session.

`APP_ICON_REQUEST` contains generation, index, and a 504-byte aligned offset.
`APP_ICON_DATA` echoes the request and adds a status byte, followed by at most
one bounded RGB565/alpha chunk. `CONTROLS_SET` contains brightness and volume;
`CONTROLS_STATE` returns both values and a status byte. These requests are
asynchronous and reserve capacity for heartbeats and handoff traffic.

Legacy terminal OPEN remains the reviewed ordinary-user shell. Terminal input,
credit, resize, and output retain their existing channel and session contract.
Graphical input is accepted only after CLAIMED and is cleared on yield, STOP,
transport loss, or epoch change. Microphone/audio, CDC controls, network
settings, maintenance, OTA, and health messages remain available for future ESP
control of Linux services.
