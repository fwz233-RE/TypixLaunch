# Linux hybrid host

The Linux host keeps the ordinary desktop alive while ESP32 owns the LCD. The
host daemon exposes the terminal shell, reviewed graphical desktop records,
network status and settings, shared brightness/audio controls, keyboard input,
touch input, microphone/audio support, and the CDC/OTA maintenance link.

`linux/protocol.py` defines the wire values. Application records use APP types
112–121, 124–127, and the display handoff types 133–136. The old native UI,
power, wake, AI, translation, and notes application types are retired. The
legacy terminal OPEN still provides the ordinary-user shell.

`Link` uses `DesktopRegistry`, `DisplaySupervisor`, `ControlWorker`, and the
network worker. Graphical OPEN starts a reviewed `mixos-desktop`/Wayland
session and waits for an authenticated output and window. CLAIM binds the
reviewed keyboard and Goodix input. YIELD releases input ownership and the
Goodix reader while the compositor, applications, runtime, and background
work continue. Reclaim rebinds input to the same live session; it never starts
a second desktop.

The display handoff is deliberately separate from application termination.
Normal square-key switching does not stop a compositor, kill a cgroup, freeze a
cgroup, close a PTY, or launch a power operation. RELEASE/STOP remains available
for explicit application shutdown and performs verified cleanup before sending
its success response. A failed cleanup retains the session and refuses a new
OPEN until the next bounded cleanup step succeeds.

The graphical supervisor uses a private runtime, delegated cgroup lifetime,
fixed DRM connector/output checks, the reviewed `labwc-pi` desktop entry, a
bounded Wayland readiness probe, and the exact Goodix bind/unbind helper. It
creates the uinput keyboard before launching the compositor and discards
application diagnostics after readiness. It does not freeze or thaw the session;
input admission and touch ownership are the handoff boundary.

The application registry reads trusted system desktop files, rejects unsafe or
unreviewed records, and revalidates the executable before launch. The ESP sees
only bounded metadata and reviewed launch vectors. Icons are served in bounded
chunks, and shared brightness/audio control work never blocks protocol
heartbeats.

`tools/deploy_apps.py` stages the current daemon, profiles, audio module, and
network authorization. Installation creates a timestamped root-owned backup
under `/var/backups/mixos-host-*` containing the previous daemon directory and
`/etc/mixos` configuration before replacing files. It never installs AI or
power-cycle helpers and never changes the boot target.

The portable tests use temporary files and fakes. They do not open DRM, touch,
serial, SSH, or systemd resources. Hardware acceptance must still verify the
actual connector, Goodix ownership, keyboard input, audio, network settings,
CDC control traffic, OTA health, and repeated Linux↔ESP32 switching on the
board.
