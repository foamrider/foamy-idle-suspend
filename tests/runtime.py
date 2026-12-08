import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

# Use real Quickshell file/process handling with mocked power, idle, media,
# logind, lock and system commands. Nothing here can suspend or lock the machine.
source = pathlib.Path(__file__).resolve().parents[1]
KIT = pathlib.Path(os.environ.get("FOAMY_KIT", pathlib.Path.home() / "GitHub/Personal/foamy-kit"))
sys.path.insert(0, str(KIT / "preview"))
import harness
import hostenv

# Sockets live in hostenv.socket_dir() so XDG_RUNTIME_DIR fits Unix's 107-byte
# sun_path limit even when TMPDIR is long ("Failed to start IPC server").
base = pathlib.Path(tempfile.mkdtemp(prefix=f"foamy-idle-suspend-{os.getpid()}-"))
sockets = hostenv.socket_dir("foamy-idle-suspend-s-")
app = base / "app"
app.mkdir()
mock = app / "mocks"
mock.mkdir()
bin_dir = base / "bin"
bin_dir.mkdir()
runtime = sockets / "runtime"
runtime.mkdir(mode=0o700)
config = base / ".config/omarchy/shell.json"
config.parent.mkdir(parents=True)
# Leave indicators uncreated at startup so late creation of stay-awake is tested.
state_dir = base / ".local/state/omarchy/indicators"
calls = base / "calls"
commons = pathlib.Path(os.environ.get("FOAMY_TEST_COMMONS", "/usr/share/omarchy/shell/Commons"))
(app / "Commons").symlink_to(commons, target_is_directory=True)
(app / "kit").symlink_to(source / "kit", target_is_directory=True)
(app / "i18n").symlink_to(source / "i18n", target_is_directory=True)
shutil.copy(source / "Policy.js", app)
service = (source / "Service.qml").read_text()
for old, new in [
    ("import Quickshell.Services.UPower", 'import "mocks" as Mock'),
    ("import Quickshell.Services.Mpris\n", ""),
    ("import Quickshell.Wayland", ""),
    ("UPower.onBattery", "Mock.TestState.onBattery"),
    ("Mpris.players.values", "Mock.TestState.players"),
    ("  IdleMonitor {", "  Mock.IdleMonitor {"),
    ("readonly property int retryBaseMs: 60000", "readonly property int retryBaseMs: 700"),
    ("readonly property int suspendWatchdogMs: 60000", "readonly property int suspendWatchdogMs: 4000"),
    ("readonly property int stayAwakeTimeoutSec: 5", "readonly property int stayAwakeTimeoutSec: 2"),
    ("readonly property int chassisTimeoutSec: 30", "readonly property int chassisTimeoutSec: 2"),
    ("readonly property int appInhibitorTimeoutSec: 5", "readonly property int appInhibitorTimeoutSec: 2"),
    ("readonly property int configRereadMs: 250", "readonly property int configRereadMs: 3000"),
]:
    assert old in service, old
    service = service.replace(old, new)
# Every command the service runs, by absolute path to its mock, with the
# number of places that run it: a mock that can't start must never fall
# through to the real command on PATH, and a new call site must be added here.
for old, new, places in [
    ('["systemctl", ', '["%s/systemctl", ' % bin_dir, 1),
    ('"omarchy", "toggle", "idle", "status"]', '"%s/omarchy", "toggle", "idle", "status"]' % bin_dir, 1),
    ('"hostnamectl", "chassis"]', '"%s/hostnamectl", "chassis"]' % bin_dir, 1),
    ('"notify-send"', '"%s/notify-send"' % bin_dir, 3),
    ('"busctl", "--system"', '"%s/busctl", "--system"' % bin_dir, 1),
    # The probes' and the lock's own `timeout`, so the test can make each one
    # unstartable.
    (
        '["timeout", "--kill-after=1s", root.inhibitorTimeoutSec',
        '["%s/inhibit-timeout", "--kill-after=1s", root.inhibitorTimeoutSec' % bin_dir,
        1,
    ),
    (
        '["timeout", "--kill-after=1s", root.appInhibitorTimeoutSec',
        '["%s/app-timeout", "--kill-after=1s", root.appInhibitorTimeoutSec' % bin_dir,
        1,
    ),
    (
        '["timeout", "--kill-after=1s", root.chassisTimeoutSec',
        '["%s/chassis-timeout", "--kill-after=1s", root.chassisTimeoutSec' % bin_dir,
        1,
    ),
    (
        '["timeout", "--kill-after=1s", "5s", "bash"',
        '["%s/probe-timeout", "--kill-after=1s", "5s", "bash"' % bin_dir,
        1,
    ),
    (
        '["timeout", "--kill-after=1s", "12s", "bash"',
        '["%s/lock-timeout", "--kill-after=1s", "12s", "bash"' % bin_dir,
        1,
    ),
    ("busctl --system --json=short call", "%s/busctl --system --json=short call" % bin_dir, 1),
    ("omarchy-shell lock ", "%s/omarchy-shell lock " % bin_dir, 2),
    ('"omarchy-shell", "idle", "status"]', '"%s/omarchy-shell", "idle", "status"]' % bin_dir, 1),
]:
    assert service.count(old) == places, (old, service.count(old))
    service = service.replace(old, new)
(app / "Service.qml").write_text(service)
(mock / "qmldir").write_text("module Mock\nsingleton TestState 1.0 State.qml\nIdleMonitor 1.0 IdleMonitor.qml\n")
(mock / "State.qml").write_text(
    "pragma Singleton\nimport QtQuick\nQtObject { property bool onBattery: true; property bool idle: false; property bool inhibited: false; property var players: []; property int arms: 0 }\n"
)
# arms counts every (re)start of the compositor idle countdown.
(mock / "IdleMonitor.qml").write_text(
    "import QtQuick\nQtObject { property bool enabled: false; property int timeout: 1; property bool respectInhibitors: false; readonly property bool isIdle: enabled && TestState.idle && !(respectInhibitors && TestState.inhibited); onEnabledChanged: if (enabled) TestState.arms++; onTimeoutChanged: if (enabled) TestState.arms++ }\n"
)
(app / "shell.qml").write_text("""import QtQuick
import Quickshell
import Quickshell.Io
import "mocks" as Mock
ShellRoot {
  Service { id: service }
  IpcHandler {
    target: "test"
    function state(battery: bool, idle: bool, inhibited: bool): string {
      Mock.TestState.idle = false
      Mock.TestState.onBattery = battery
      Mock.TestState.inhibited = inhibited
      Mock.TestState.idle = idle
      return "ok"
    }
    function playing(value: bool): string { Mock.TestState.players = value ? [{isPlaying: true}] : [{isPlaying: false}]; return "ok" }
    function arms(): string { return String(Mock.TestState.arms) }
    function duplicate(): string { service.requestSuspend("battery"); return "ok" }
    // Input, and the status from right before it. One call is one JavaScript
    // turn: no timer or process exit can run between the two.
    function input(battery: bool): string {
      var before = service.statusJson()
      Mock.TestState.idle = false
      Mock.TestState.onBattery = battery
      Mock.TestState.inhibited = false
      return before
    }
    // A Stay awake read started without a file event, and whether a change
    // is queued for after the running read.
    function readStayAwake(): string { service.refreshStayAwakeState(); return "ok" }
    function stayAwakeQueued(): string { return String(service.stateRefreshPending) }
    // The test, not the clock, runs the chassis retry: chassisRetry() says
    // when the next check is due (ms, or "none"), fireChassisRetry() runs it
    // now as the timer would, stopped first: a single-shot timer is no
    // longer running when it triggers.
    function chassisRetry(): string {
      var timer = service.chassisRetryTimer
      return timer && timer.running ? String(timer.interval) : "none"
    }
    function fireChassisRetry(): string {
      var timer = service.chassisRetryTimer
      if (!timer || !timer.running)
        return "none"
      timer.stop()
      timer.triggered()
      return "ok"
    }
  }
}
""")
# One bash mock for every command: bash starts in a few milliseconds where
# Python needs tens, and on a loaded machine a slow mock outran the test's
# short watchdog and probe deadlines. State lives in files under $HOME; calls
# that matter (systemctl, notify-send, the lock request) go to $HOME/calls as
# JSON arrays.
command = r"""#!/bin/bash
home=$HOME
name=${0##*/}
json() {
  local out='[' sep='' s
  for s in "$name" "$@"; do
    s=${s//\\/\\\\}; s=${s//\"/\\\"}
    out+="$sep\"$s\""; sep=', '
  done
  printf '%s]\n' "$out" >> "$home/calls"
}
read_or() { if [[ -e $home/$1 ]]; then tr -d '\n' < "$home/$1"; else printf '%s' "$2"; fi; }
case $name in
  hostnamectl)
    # Killed from elsewhere (the OOM killer) long before the deadline:
    # timeout passes the SIGKILL on to itself.
    [[ -e $home/chassis-killed ]] && kill -KILL $$
    if [[ -e $home/hang-chassis ]]; then
      echo $$ > "$home/chassis-pid"
      # One that ignores SIGTERM is stopped only by timeout's --kill-after.
      [[ $(< "$home/hang-chassis") == stubborn ]] && trap '' TERM
      exec sleep 30
    fi
    if [[ -e $home/chassis-error ]]; then
      # 300 x U+1F634, two UTF-16 units each: the cut must keep whole characters.
      printf '\360\237\230\264%.0s' {1..300} >&2
      # Then more than the service keeps (4096 characters): the start it
      # keeps must still hold the line status shows.
      printf '\nsecond line\n%8192s\n' '' >&2
      exit 1
    fi
    # chassis-failures holds how many more checks fail before one answers.
    left=$(read_or chassis-failures 0)
    if ((left > 0)); then
      echo $((left - 1)) > "$home/chassis-failures"
      echo 'Could not get property: Connection timed out' >&2
      exit 1
    fi
    echo laptop ;;
  omarchy)
    if [[ -e $home/hang-state ]]; then
      # One that ignores SIGTERM is stopped only by timeout's --kill-after.
      [[ $(< "$home/hang-state") == stubborn ]] && trap '' TERM
      sleep 30
    fi
    if [[ -e $home/bad-state ]]; then answer='invalid state'
    elif [[ -e $home/.local/state/omarchy/indicators/stay-awake ]]; then answer='{"enabled": true}'
    else answer='{"enabled": false}'; fi
    # state-hold keeps this read in flight with the answer it took at its
    # start; state-held tells the test that the answer is taken.
    if [[ -e $home/state-hold ]]; then
      : > "$home/state-held"
      while [[ -e $home/state-hold ]]; do sleep 0.02; done
    fi
    echo "$answer"
    echo x >> "$home/state-reads"
    # Then more than the service keeps (see the wrappers below).
    if [[ -e $home/flood-omarchy ]]; then printf '%8192s\n' ''; fi ;;
  busctl)
    if [[ " $* " == *" get-property "* ]]; then
      if [[ -e $home/inhibitor-fail ]]; then
        # The file's text, if any, is the reason.
        reason=$(read_or inhibitor-fail '')
        echo "Failed to get property BlockInhibited: ${reason:-Connection timed out}" >&2; exit 1
      fi
      if [[ -e $home/inhibitor-hang ]]; then
        # Ignores SIGTERM: only timeout's --kill-after stops it.
        trap '' TERM
        exec sleep 30
      fi
      if [[ -e $home/inhibitor-garbage ]]; then echo garbage
      else printf '{"type": "s", "data": "%s"}\n' "$(read_or block-inhibited '')"; fi
    else
      printf '{"type": "s", "data": ["%s"]}\n' "$(read_or "can-${!#}" yes)"
    fi ;;
  omarchy-shell)
    if [[ $1 == lock && $2 == status ]]; then
      if [[ -e $home/final-check-ready && -e $home/hold-final-status ]]; then
        touch "$home/final-status-held"
        while [[ -e $home/hold-final-status ]]; do sleep 0.01; done
      fi
      if [[ -e $home/lock-requested && ! -e $home/lock-hold ]]; then touch "$home/locked"; fi
      secure=false requested=false
      [[ -e $home/locked ]] && secure=true requested=true
      [[ -e $home/lock-requested ]] && requested=true
      printf '{"secure": %s, "requested": %s}\n' "$secure" "$requested"
      if [[ -e $home/fail-final-status && -e $home/final-check-ready ]]; then exit 7; fi
    elif [[ $1 == idle && $2 == status ]]; then
      # The stock idle service's status. Each read is counted in app-checks,
      # not in calls: the tests count lock requests there.
      echo x >> "$home/app-checks"
      if [[ -e $home/locked ]]; then
        if [[ -e $home/unlock-during-inhibitors ]]; then rm -f "$home/locked" "$home/lock-requested"; fi
        if [[ -e $home/hold-final-status || -e $home/fail-final-status ]]; then touch "$home/final-check-ready"; fi
      fi
      if [[ -e $home/idle-hang ]]; then
        # Ignores SIGTERM: only timeout's --kill-after stops it.
        trap '' TERM
        exec sleep 30
      fi
      # The file's text is what omarchy-shell says on stderr, as for
      # "Target not found." (no idle service) or "omarchy-shell is not responding".
      if [[ -e $home/idle-fail ]]; then
        printf '%s\n' "$(< "$home/idle-fail")" >&2
        exit 1
      fi
      if [[ -e $home/idle-garbage ]]; then echo garbage
      elif [[ -e $home/idle-status-45 ]]; then
        # Omarchy 4.5's: no appInhibitors.
        echo '{"enabled":true,"stayAwake":false,"stayAwakeStateLoaded":true,"idle":true,"inIdleCycle":true,"screensaverWindows":0}'
      else
        # Omarchy 4.6's: app-inhibitors holds the list.
        printf '{"enabled":true,"stayAwake":false,"stayAwakeStateLoaded":true,"appInhibitors":%s,"idle":true,"inIdleCycle":true}\n' \
          "$(read_or app-inhibitors '[]')"
      fi
      # Past the 65536 characters the service keeps of this reply.
      if [[ -e $home/idle-flood ]]; then printf '%70000s\n' ''; fi
    else
      json "$@"
      reply=$(read_or lock-reply ok)
      # While lock-hold exists the lock stays requested, not secure, so the
      # test can act during "locking" however slow the machine is.
      if [[ $reply == ok && -e $home/lock-hold ]]; then touch "$home/lock-requested"
      elif [[ $reply == ok ]]; then touch "$home/locked"; fi
      echo "$reply"
    fi ;;
  systemctl)
    json "$@"
    [[ -e $home/hang-sleep ]] && exec sleep 30
    if [[ -e $home/sleep-hold ]]; then
      : > "$home/sleep-held"
      while [[ -e $home/sleep-hold ]]; do sleep 0.02; done
    fi
    sleep 0.1
    # The next attempt must lock again.
    rm -f "$home/locked" "$home/lock-requested"
    if [[ -e $home/fail-sleep ]]; then
      reason=$(< "$home/fail-sleep")
      # "flood": an error line, then more than the service keeps.
      if [[ $reason == flood ]]; then
        printf 'mock sleep refused.\n%8192s\n' '' >&2
      elif [[ -n $reason ]]; then
        printf '%s\n' "$reason" >&2
      else
        printf 'mock sleep unavailable.\nPlease retry operation after closing inhibitors.\n' >&2
      fi
      exit 1
    fi ;;
  *) json "$@" ;;
esac
"""
for name in ["hostnamectl", "omarchy", "systemctl", "notify-send", "busctl", "omarchy-shell"]:
    file = bin_dir / name
    file.write_text(command)
    file.chmod(0o755)
inhibit_timeout, probe_timeout, lock_timeout, chassis_timeout, app_timeout = (
    bin_dir / n for n in ("inhibit-timeout", "probe-timeout", "lock-timeout", "chassis-timeout", "app-timeout")
)
for wrapper in (inhibit_timeout, probe_timeout, lock_timeout, chassis_timeout, app_timeout):
    # flood-<wrapper name> in $HOME: after the command's own output, 8192
    # blank characters, twice what the service keeps. Every reader skips
    # blank space, so read whole, the command's usual answer would count.
    wrapper.write_text(
        "#!/bin/bash\n"
        "if [[ ${0##*/} == lock-timeout && -e $HOME/lock-probe-output ]]; then\n"
        '  cat "$HOME/lock-probe-output"; code=$(< "$HOME/lock-probe-code")\n'
        '  if [[ $code == crash ]]; then kill -KILL "$$"; fi; exit "$code"\n'
        'fi\n[[ -e $HOME/flood-${0##*/} ]] || exec timeout "$@"\n'
        'timeout "$@"\nstatus=$?\nprintf "%8192s\\n" ""\nexit $status\n'
    )
    wrapper.chmod(0o755)
# This machine (and most stock installs) cannot hibernate.
(base / "can-CanSuspendThenHibernate").write_text("na")
(base / "can-CanHibernate").write_text("na")
# The kit's isolation for a qs the test starts itself: no Omarchy bin
# directory or AppImage entry ($APPDIR) on PATH or LD_LIBRARY_PATH, dead
# audio, system-bus and session-bus addresses, and no display variables. The
# inhibitor subscription uses a private bus without service activation.
# All lock, power and inhibitor queries still use the mocks above.
env = hostenv.isolate(
    dict(
        os.environ,
        HOME=str(base),
        XDG_RUNTIME_DIR=str(runtime),
        QT_QPA_PLATFORM="offscreen",
        QT_QPA_PLATFORMTHEME="basic",
        QT_STYLE_OVERRIDE="Fusion",
    ),
    base,
    session_bus=f"unix:path={sockets}/no-session-bus",
)
env["PATH"] = str(bin_dir) + ":" + env["PATH"]
# Temporary XDG directories too: 4.5's Commons reads the language from the
# config home, and the desktop's choice must not leak into the notifications.
env.update(
    XDG_CONFIG_HOME=str(base / ".config"),
    XDG_STATE_HOME=str(base / ".local/state"),
    XDG_CACHE_HOME=str(base / ".cache"),
    XDG_DATA_HOME=str(base / ".local/share"),
    DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={sockets}/system-bus",
    PULSE_SERVER=f"unix:{sockets}/no-pulse",
    PIPEWIRE_REMOTE=f"{sockets}/no-pipewire",
)
env.pop("OMARCHY_LANGUAGE_FILE", None)


# Atomic, like the shell's own shell.json writes (FileView atomicWrites): an
# in-place write can be read half-done, which pauses sleep for a moment and
# restarts the idle countdown.
def write_config(extra=None, **settings):
    plugins = [{"id": "foamy.idle-suspend", **settings}] + (extra or [])
    replacement = config.with_suffix(".tmp")
    replacement.write_text(json.dumps({"version": 1, "plugins": plugins}))
    replacement.replace(config)


def ipc(target, method, *args):
    return subprocess.check_output(
        ["qs", "ipc", "-p", str(app), "call", target, method, *[str(a).lower() for a in args]],
        env=env,
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=15,
    ).strip()


def status():
    return json.loads(ipc("foamy.idle-suspend", "status"))


# The limits only bound how long a broken run takes to fail: a loaded machine
# (parallel test runs, Python mocks starting slowly) needs the room, and a
# passing wait returns as soon as its condition holds. A status poll can take
# seconds under load while idle retries keep sleeping (700 ms apart here), so
# a wait for "slept again" counts at least one more call, never exactly one.
def wait_for(predicate, timeout=30, message="Timed out"):
    if isinstance(timeout, str):
        timeout, message = 30, timeout
    last = None

    def ready():
        nonlocal last
        try:
            last = status()
        except (ValueError, subprocess.SubprocessError) as error:
            last = error
            return None
        return last if predicate(last) else None

    value = harness.wait_for(ready, timeout, stop=stopped)
    if value is None:
        raise AssertionError(f"{message}: {last}")
    return value


def stopped():
    return process.exit_status() is not None


def recorded(name=None):
    lines = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    return [line for line in lines if name is None or line[0] == name]


# Every sleep request refuses interactive authorization: polkit must never
# prompt behind the lock with nobody there. Returns [name, action] per call.
def sleep_calls():
    calls_made = recorded("systemctl")
    assert all(line[1:2] == ["--no-ask-password"] and len(line) == 3 for line in calls_made), calls_made
    return [[line[0], line[2]] for line in calls_made]


def notes():
    calls_made = recorded("notify-send")
    assert all(line[-3] == "--" for line in calls_made), ("notify-send called without --", calls_made)
    return [line[-2] for line in calls_made]


# Failure backoff in this test (retryBaseMs 700): a status poll can be slower
# than the first retry, so a check accepts whichever streak it sees.
BACKOFF_MS = {1: 1400, 2: 2800, 3: 5600, 4: 10500}


def backoff_ok(value):
    return value["retryInMs"] == BACKOFF_MS.get(min(value["failureStreak"], 4))


# The user is back: input, and (once no attempt is running) the screen
# unlocked, so a lock left by a skipped attempt can't count for the next one.
def active(battery=True):
    ipc("test", "state", battery, False, False)
    wait_for(lambda s: s["phase"] == "idle" and not s["retryScheduled"])
    for name in ("locked", "lock-requested"):
        (base / name).unlink(missing_ok=True)


# Deny privileged monitoring as a normal system bus does. dbus-monitor
# subscribes through ordinary match rules. Hide the short-lived fixture
# sender's ownership changes: only its inhibitor property signal can
# invalidate the lock confirmation in this test.
bus_config = base / "bus.conf"
bus_config.write_text(f"""<busconfig>
  <type>system</type><listen>{env["DBUS_SYSTEM_BUS_ADDRESS"]}</listen><auth>EXTERNAL</auth>
  <policy context="default"><allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/>
    <deny send_interface="org.freedesktop.DBus.Monitoring"/>
    <deny receive_sender="org.freedesktop.DBus" receive_interface="org.freedesktop.DBus" receive_member="NameOwnerChanged"/>
  </policy>
</busconfig>""")


def start_private_bus():
    return hostenv.ProcessGroup(
        ["dbus-daemon", f"--config-file={bus_config}", "--nofork", "--nopidfile"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


private_bus = start_private_bus()
write_config()
log = (base / "runtime.log").open("w")
passed = False
# qs leads its own process group: stop() also ends the mocks and scripts its
# Processes started, where Popen.terminate() reached qs alone.
process = hostenv.ProcessGroup(["qs", "-p", str(app), "--no-color"], env=env, stdout=log, stderr=log)
try:
    assert harness.wait_for((sockets / "system-bus").exists, 5), "private system bus did not start"
    value = wait_for(lambda s: s["enabled"] and s["chassisLoaded"] and s["actionSupport"])
    try:
        wait_for(lambda _s: False, 0, None)
    except AssertionError as timeout_err:
        assert "None:" in str(timeout_err), timeout_err
    else:
        raise AssertionError("wait_for did not raise AssertionError on timeout")
    assert value["policy"]["batteryTimeoutSec"] == 900 and value["policy"]["acTimeoutSec"] is None
    assert (
        value["policy"]["suspendAction"] == "auto"
        and value["effectiveAction"] == "suspend"
        and value["autoAction"] == "suspend"
    )
    assert value["actionSupport"]["suspend-then-hibernate"] == "na" and not value["actionFallback"]
    # A Wayland idle inhibitor (a video call, a fullscreen player) keeps the
    # monitor from going idle only because the service asks it to respect
    # inhibitors; an idle monitor would start an attempt inside this call.
    ipc("test", "state", True, True, True)
    value = status()
    assert value["monitors"]["batteryEnabled"] and not value["monitors"]["batteryIdle"] and value["phase"] == "idle", (
        value
    )
    assert not sleep_calls(), "Wayland inhibitor did not block sleep"
    # Lock first, then sleep only once the lock reports secure.
    ipc("test", "state", True, True, False)
    wait_for(lambda s: len(sleep_calls()) >= 1)
    order = [line[0] for line in recorded() if line[0] in ("omarchy-shell", "systemctl")]
    assert order[:2] == ["omarchy-shell", "systemctl"], order
    assert sleep_calls()[0] == ["systemctl", "suspend"], sleep_calls()
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["lastLockResult"] == "secure" and value["failureStreak"] == 0 and value["lastError"] == "", value
    # Woken without input and still idle: ask again after the retry delay.
    wait_for(lambda s: len(sleep_calls()) >= 2)
    active()
    print("PASS: lock then suspend, retry after a wake without input")

    # Hold the probe across an idle deadline. Only its completed answer (or
    # the answer of a queued successor) can permit sleep.
    def idle_during_status_read(result):
        hold = base / "state-hold"
        held = base / "state-held"
        awake = state_dir / "stay-awake"
        bad = base / "bad-state"
        count = len(sleep_calls())
        if result == "invalid":
            bad.touch()
        hold.touch()
        ipc("test", "readStayAwake")
        wait_for(lambda _s: held.exists())
        if result == "enabled":
            # The held read already sampled false; the next one must decide.
            awake.touch()
            ipc("test", "readStayAwake")
        ipc("test", "state", True, True, False)
        wait_for(lambda s: s["phase"] == "waiting-stay-awake" or len(sleep_calls()) > count)
        assert len(sleep_calls()) == count, "systemctl ran during the Stay awake read"
        hold.unlink()
        if result == "disabled":
            wait_for(lambda _s: len(sleep_calls()) > count)
        else:
            expected = True if result == "enabled" else None
            wait_for(lambda s: s["phase"] == "idle" and s["stayAwake"] is expected)
            assert len(sleep_calls()) == count, "a stale Stay awake result permitted sleep"
        active()
        held.unlink()
        awake.unlink(missing_ok=True)
        bad.unlink(missing_ok=True)
        ipc("test", "readStayAwake")
        wait_for(lambda s: s["enabled"] and s["stayAwake"] is False)

    for result in ("enabled", "invalid", "disabled"):
        idle_during_status_read(result)
    print("PASS: the idle deadline waits for the latest Stay awake result before sleep")
    # "auto" re-asks logind on every attempt: once hibernation is set up it
    # uses suspend-then-hibernate, and plain suspend again when it is not.
    (base / "can-CanSuspendThenHibernate").write_text("yes")
    ipc("test", "state", True, True, False)
    wait_for(lambda s: sleep_calls()[-1] == ["systemctl", "suspend-then-hibernate"])
    assert status()["autoAction"] == "suspend-then-hibernate" and not status()["actionFallback"]
    active()
    (base / "can-CanSuspendThenHibernate").write_text("na")
    ipc("test", "state", True, True, False)
    wait_for(lambda s: sleep_calls()[-1] == ["systemctl", "suspend"] and s["autoAction"] == "suspend")
    active()
    assert not [n for n in notes() if "isn't available" in n], "auto never notifies a fallback"
    print("PASS: auto resolves per attempt (suspend-then-hibernate when logind says yes, else suspend)")

    # An unrelated shell.json write keeps the idle countdown running. The
    # lockBeforeSuspend change after them doesn't touch the idle monitors; once
    # it shows, the service has read every write before it. The writes are
    # spaced: Quickshell 0.3.2's file watcher can miss a write that lands within
    # a millisecond of another. That is a Quickshell bug, left to upstream.
    def log_text():
        return (base / "runtime.log").read_text(errors="replace")

    arms = int(ipc("test", "arms"))
    cfg_start = len(log_text())
    write_config(extra=[{"id": "foamy.other", "value": 1}])
    time.sleep(0.4)
    replacement = config.with_suffix(".new")
    replacement.write_text(config.read_text())
    replacement.replace(config)
    time.sleep(0.4)
    write_config(extra=[{"id": "foamy.other", "value": 1}], lockBeforeSuspend=False)
    wait_for(lambda s: s["policy"]["lockBeforeSuspend"] is False)
    write_config()
    wait_for(lambda s: s["policy"]["lockBeforeSuspend"] is True)
    assert int(ipc("test", "arms")) == arms and status()["configValid"], "unrelated writes restarted the countdown"
    # Only the two lockBeforeSuspend writes take effect. An unrelated write that
    # applied again would also reset the once-per-configuration notices.
    harness.wait_for(
        lambda: log_text()[cfg_start:].count("config-ready") >= 2, 30, stop=lambda: process.exit_status() is not None
    )
    assert log_text()[cfg_start:].count("config-ready") == 2, log_text()[cfg_start:]

    # A tool that rewrites shell.json in place (truncate, then write) can be
    # read half-done: the configuration in force stays, and the file is read
    # again (after 3 s here, 250 ms in the shell) before an error counts.
    def log_shows(text, start):
        return harness.wait_for(lambda: text in log_text()[start:], 30, stop=lambda: process.exit_status() is not None)

    start = len(log_text())
    full = json.dumps({"version": 1, "plugins": [{"id": "foamy.idle-suspend", "acTimeoutSec": 1700}]})
    with config.open("w") as f:
        f.write(full[:25])
        f.flush()
        assert log_shows("config-partial", start), log_text()[start:]
        assert status()["configValid"], "a half-written file replaced the configuration"
        f.write(full[25:])
    value = wait_for(lambda s: s["policy"]["acTimeoutSec"] == 1700 and s["configValid"])
    assert "config-error" not in log_text()[start:], log_text()[start:]
    assert int(ipc("test", "arms")) == arms, "an in-place write restarted the countdown"
    # A file that stays unreadable takes effect after the re-read.
    start = len(log_text())
    with config.open("w") as f:
        f.write('{"version": 1, "plugins": [')
    assert log_shows("config-partial", start), log_text()[start:]
    value = wait_for(lambda s: not s["configValid"])
    assert "JSON" in value["lastError"] and not value["enabled"], value
    write_config()
    wait_for(lambda s: s["configValid"] and s["policy"]["acTimeoutSec"] is None)
    # Include multibyte text so a character count cannot stand in for the byte cap.
    limit = 1024 * 1024
    raw = json.dumps(
        {"version": 1, "plugins": [{"id": "foamy.idle-suspend", "acTimeoutSec": 77}], "label": "ø" * 100},
        ensure_ascii=False,
    ).encode()
    replacement = config.with_suffix(".new")
    replacement.write_bytes(raw.ljust(limit, b" "))
    replacement.replace(config)
    wait_for(lambda s: s["configValid"] and s["policy"]["acTimeoutSec"] == 77)

    # Linux accounts for reads by the service and its reaped helpers here.
    # A post-buffering size check would still read the entire large file.
    def service_bytes_read():
        counters = pathlib.Path(f"/proc/{process.pid}/io").read_text().splitlines()
        return int(dict(line.split(": ") for line in counters)["rchar"])

    for size in (limit + 1, 32 * limit):
        with replacement.open("wb") as output:
            output.write(raw.ljust(limit + 1, b" "))
            output.truncate(size)
        before = service_bytes_read()
        replacement.replace(config)
        value = wait_for(lambda s: not s["configValid"], message="accepted a shell.json over the byte limit")
        assert not value["enabled"] and "1048576" in value["lastError"], value
        if size > limit + 1:
            assert service_bytes_read() - before < size, "read the entire oversized shell.json before rejecting it"
        write_config()
        wait_for(lambda s: s["configValid"] and s["enabled"])
    # Media playback defers sleep until it stops.
    ipc("test", "playing", True)
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["deferredReason"] == "media-playing" and s["mediaPlaying"])
    # The fixed sleeps below are quiet periods: they check that nothing happens
    # (a sleep request, a second report) within a time the service would need.
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept while media was playing"
    ipc("test", "playing", False)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # A logind idle/sleep block inhibitor defers; it is checked again while idle.
    (base / "block-inhibited").write_text("handle-lid-switch:idle")
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["deferredReason"] == "inhibited" and s["retryScheduled"])
    time.sleep(0.3)
    assert len(sleep_calls()) == count
    (base / "block-inhibited").write_text("shutdown")
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    (base / "block-inhibited").unlink()
    # An inhibitor check that fails is no answer, never "no inhibitor": sleep
    # waits, says why and asks again while idle.
    (base / "inhibitor-fail").touch()
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["retryScheduled"])
    assert (
        value["lastError"]
        == "Couldn't check logind inhibitors: Failed to get property BlockInhibited: Connection timed out"
    ), value
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although the inhibitor check failed"
    (base / "inhibitor-fail").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["lastError"] == "", value
    active()
    # A check that ignores SIGTERM at its deadline ends by --kill-after's
    # SIGKILL: that is no answer within the deadline too.
    (base / "inhibitor-hang").touch()
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["retryScheduled"])
    assert value["lastError"] == "Couldn't check logind inhibitors: no answer within 3 seconds", value
    assert len(sleep_calls()) == count, "slept although the inhibitor check got no answer"
    (base / "inhibitor-hang").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # A check that can't start ends the attempt the same way, also after
    # checks that ran (no attempt is left at "checking").
    inhibit_timeout.chmod(0o644)
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["phase"] == "idle")
    assert value["lastError"] == "Couldn't check logind inhibitors: busctl couldn't start", value
    inhibit_timeout.chmod(0o755)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # An action probe that can't start is no answer for any action, like a
    # failed busctl call inside it: the attempt goes on (systemctl decides)
    # instead of staying at "probing".
    probe_timeout.chmod(0o644)
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: len(sleep_calls()) >= count + 1 and s["phase"] == "idle")
    assert value["actionSupport"] == {} and value["effectiveAction"] == "suspend", value
    probe_timeout.chmod(0o755)
    active()
    # A second idle request for the same source while the lock comes up starts
    # no second attempt: it is skipped inside the call, and the attempt that
    # runs still ends in a sleep request.
    hold = base / "lock-hold"
    locks = len(recorded("omarchy-shell"))
    hold.touch()
    ipc("test", "state", True, True, False)
    # The lock script records its request only after "locking" shows.
    wait_for(lambda s: s["phase"] == "locking" and len(recorded("omarchy-shell")) == locks + 1)
    ipc("test", "duplicate")
    value = status()
    # Nothing else logs while the lock is held.
    assert value["phase"] == "locking" and value["lastEvent"] == "suspend-skipped: request already running", value
    count = len(sleep_calls())
    hold.unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # The user comes back while the lock comes up: no sleep request once the
    # lock is secure. The phase stays "locking" until the lock has answered.
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    ipc("test", "state", True, False, False)
    hold.unlink()
    wait_for(lambda s: s["phase"] == "idle")
    assert len(sleep_calls()) == count, "slept although the user came back while the screen locked"
    active()
    # Playback or an inhibitor that starts while the lock comes up still defers.
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    ipc("test", "playing", True)
    hold.unlink()
    wait_for(lambda s: s["deferredReason"] == "media-playing" and s["phase"] == "idle")
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although media started during locking"
    ipc("test", "playing", False)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    (base / "block-inhibited").write_text("sleep")
    hold.unlink()
    wait_for(lambda s: s["deferredReason"] == "inhibited" and s["phase"] == "idle")
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although an inhibitor appeared during locking"
    (base / "block-inhibited").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # An unreadable reply to the check after locking defers too.
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    (base / "inhibitor-garbage").touch()
    hold.unlink()
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["phase"] == "idle")
    assert value["lastError"] == "Couldn't check logind inhibitors: busctl's reply didn't parse", value
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although the check after locking failed"
    (base / "inhibitor-garbage").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # Apps holding org.freedesktop.ScreenSaver, as Omarchy 4.6's idle service
    # lists them, defer sleep before the lock: no lock request and no sleep,
    # but checks again while idle, and sleep once the app lets go.
    app_inhibitors = base / "app-inhibitors"
    app_checks = base / "app-checks"

    def app_check_count():
        return len(app_checks.read_text().splitlines()) if app_checks.exists() else 0

    firefox = [{"app": "Firefox", "reason": "video-playing"}]
    app_inhibitors.write_text(json.dumps(firefox))
    count, locks, checks = len(sleep_calls()), len(recorded("omarchy-shell")), app_check_count()
    ipc("test", "state", True, True, False)
    value = wait_for(
        lambda s: s["deferredReason"] == "app-inhibited" and s["retryScheduled"],
        message="sleep didn't wait for an app holding a ScreenSaver inhibit",
    )
    assert value["appInhibitorState"] == "inhibited" and value["appInhibitors"] == firefox, value
    # The retry asked again while the app still held it.
    wait_for(lambda s: app_check_count() >= checks + 2 and s["deferredReason"] == "app-inhibited")
    assert len(sleep_calls()) == count, "slept although an app held a ScreenSaver inhibit"
    assert len(recorded("omarchy-shell")) == locks, "locked although an app held a ScreenSaver inhibit"
    app_inhibitors.write_text("[]")
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["appInhibitorState"] == "none" and value["appInhibitors"] == [] and value["lastError"] == "", value
    active()
    # An app that takes one while the lock comes up still keeps the computer
    # awake: the check after the lock sees it.
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    app_inhibitors.write_text(json.dumps([{"app": "Chromium", "reason": "WebRTC has active PeerConnections"}]))
    hold.unlink()
    value = wait_for(lambda s: s["deferredReason"] == "app-inhibited" and s["phase"] == "idle")
    assert value["lastLockResult"] == "secure" and value["appInhibitors"][0]["app"] == "Chromium", value
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although an app took a ScreenSaver inhibit during locking"
    app_inhibitors.write_text("[]")
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # A check that fails, hangs past its deadline (ignoring SIGTERM), can't
    # start, prints more than the service keeps or prints something else is no
    # answer: sleep waits, says why, and goes ahead once a check answers.
    idle_fail = base / "idle-fail"
    for make, undo, error in [
        (
            lambda: idle_fail.write_text("omarchy-shell is not responding"),
            idle_fail.unlink,
            "omarchy-shell is not responding",
        ),
        (lambda: (base / "idle-hang").touch(), (base / "idle-hang").unlink, "no answer within 2 seconds"),
        (lambda: app_timeout.chmod(0o644), lambda: app_timeout.chmod(0o755), "omarchy-shell couldn't start"),
        (
            lambda: (base / "idle-flood").touch(),
            (base / "idle-flood").unlink,
            "the idle status printed more than 65536 characters",
        ),
        (lambda: (base / "idle-garbage").touch(), (base / "idle-garbage").unlink, "the idle status didn't parse"),
    ]:
        make()
        count, locks = len(sleep_calls()), len(recorded("omarchy-shell"))
        ipc("test", "state", True, True, False)
        value = wait_for(
            lambda s: s["deferredReason"] == "app-inhibitor-check-failed" and s["retryScheduled"],
            message="sleep didn't wait after a failed app inhibitor check (" + error + ")",
        )
        assert value["lastError"] == "Couldn't check app inhibitors: " + error, value
        assert value["appInhibitorState"] == "failed", value
        assert len(sleep_calls()) == count and len(recorded("omarchy-shell")) == locks, (
            "locked or slept although the app inhibitor check failed: " + error
        )
        undo()
        wait_for(lambda _s, count=count: len(sleep_calls()) >= count + 1)
        value = wait_for(lambda s: s["phase"] == "idle")
        assert value["lastError"] == "" and value["appInhibitorState"] == "none", value
        active()
    # The same after locking, right before sleep.
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    idle_fail.write_text("omarchy-shell is not responding")
    hold.unlink()
    value = wait_for(lambda s: s["deferredReason"] == "app-inhibitor-check-failed" and s["phase"] == "idle")
    assert value["lastLockResult"] == "secure", value
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although the app inhibitor check after locking failed"
    idle_fail.unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # Omarchy 4.5's idle status lists no app inhibitors (nothing owns the
    # D-Bus name there), and without the stock idle service nothing owns it
    # either: sleep goes ahead, after the lock, and status says which.
    for make, undo, state in [
        (lambda: (base / "idle-status-45").touch(), (base / "idle-status-45").unlink, "unsupported"),
        (lambda: idle_fail.write_text("Target not found."), idle_fail.unlink, "no-idle-service"),
    ]:
        make()
        count, locks = len(sleep_calls()), len(recorded("omarchy-shell"))
        ipc("test", "state", True, True, False)
        wait_for(
            lambda _s, count=count: len(sleep_calls()) >= count + 1,
            message="sleep didn't go ahead with app inhibitor state " + state,
        )
        value = wait_for(lambda s: s["phase"] == "idle")
        assert value["appInhibitorState"] == state and value["lastError"] == "", value
        assert len(recorded("omarchy-shell")) >= locks + 1, "slept without locking first"
        undo()
        active()
    # lockBeforeSuspend false: one check, right before sleep, and no lock.
    write_config(lockBeforeSuspend=False)
    wait_for(lambda s: s["policy"]["lockBeforeSuspend"] is False)
    app_inhibitors.write_text(json.dumps(firefox))
    count, locks = len(sleep_calls()), len(recorded("omarchy-shell"))
    ipc("test", "state", True, True, False)
    wait_for(
        lambda s: s["deferredReason"] == "app-inhibited" and s["retryScheduled"],
        message="sleep didn't wait for an app holding a ScreenSaver inhibit (lockBeforeSuspend false)",
    )
    time.sleep(0.3)
    assert len(sleep_calls()) == count, "slept although an app held a ScreenSaver inhibit (no lock)"
    app_inhibitors.write_text("[]")
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    assert len(recorded("omarchy-shell")) == locks, "lockBeforeSuspend false must not lock"
    active()
    write_config()
    wait_for(lambda s: s["policy"]["lockBeforeSuspend"] is True)
    print(
        "PASS: apps holding a ScreenSaver inhibit (Omarchy 4.6) defer sleep before the lock and after it, with or without lockBeforeSuspend, and sleep follows once they let go; a failed, hung, unstartable, oversized or unreadable check defers and recovers; Omarchy 4.5 and a missing idle service sleep as before"
    )
    # Power source changes while an attempt is locking: the new source's single
    # idle notification must still lead to sleep once the old attempt ends.
    write_config(acTimeoutSec=1)
    wait_for(lambda s: s["policy"]["acTimeoutSec"] == 1)
    count = len(sleep_calls())
    hold.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["phase"] == "locking")
    ipc("test", "state", False, True, False)
    hold.unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    assert status()["onBattery"] is False
    active(False)
    write_config()
    wait_for(lambda s: s["policy"]["acTimeoutSec"] is None)
    # Turning pauseForMedia off re-evaluates an attempt deferred for media.
    ipc("test", "playing", True)
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    wait_for(lambda s: s["deferredReason"] == "media-playing")
    write_config(pauseForMedia=False)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    assert status()["mediaPlaying"] is True
    active()
    ipc("test", "playing", False)
    write_config()
    wait_for(lambda s: s["policy"]["pauseForMedia"] is True)
    print(
        "PASS: unrelated config writes and in-place rewrites keep the countdown, an unreadable file applies after the re-read, MPRIS playback and logind inhibitors defer sleep, also when they start during locking; a failed or unreadable inhibitor check, or one that hangs and ignores SIGTERM, defers and retries; a repeated idle request while locking starts no second attempt; input while locking gives no sleep; a power-source change mid-attempt and turning pauseForMedia off still lead to sleep"
    )
    # No secure lock, no sleep: notify once and retry while idle.
    (base / "lock-reply").write_text("missing-pam")
    count = len(sleep_calls())
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["lastLockResult"] == "missing-pam" and s["retryScheduled"])
    assert value["failureStreak"] >= 1 and backoff_ok(value), value
    wait_for(lambda s: s["failureStreak"] >= 2)
    assert len(sleep_calls()) == count, "slept without a secure lock"
    assert notes().count("Screen didn't lock") == 1, notes()
    active()
    # A lock that never reports secure ends in a timeout (the status poll runs
    # out, or the outer timeout stops it): no sleep either.
    (base / "lock-reply").write_text("failed")
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["lastLockResult"] == "timeout" and s["phase"] == "idle")
    assert value["failureStreak"] >= 1 and value["lastError"] == "The screen did not lock (timeout)", value
    assert len(sleep_calls()) == count, "slept although the lock timed out"
    # notify-send runs detached: wait for it to record the call.
    wait_for(lambda s: notes().count("Screen didn't lock") == 2)
    active()
    (base / "lock-reply").unlink()
    # A lock that can't start is no secure lock: no sleep, the usual report
    # and a retry, instead of staying at "locking".
    lock_timeout.chmod(0o644)
    ipc("test", "state", True, True, False)
    value = wait_for(lambda s: s["lastLockResult"] == "start-failed" and s["phase"] == "idle")
    assert value["lastError"] == "The screen did not lock (start-failed)" and value["retryScheduled"], value
    assert len(sleep_calls()) == count, "slept although the lock couldn't start"
    wait_for(lambda s: notes().count("Screen didn't lock") == 3)
    lock_timeout.chmod(0o755)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active()
    # An affirmative word counts only in a successful, complete probe reply.
    probe_output = base / "lock-probe-output"
    for code, output in [(7, "secure\n"), ("crash", "secure\n"), (0, "unexpected\nsecure\n")]:
        count = len(sleep_calls())
        checks = app_check_count()
        probe_output.write_text(output)
        (base / "lock-probe-code").write_text(str(code))
        ipc("test", "state", True, True, False)
        value = wait_for(lambda s, count=count: s["failureStreak"] or len(sleep_calls()) > count)
        assert len(sleep_calls()) == count, f"slept after invalid lock confirmation {(code, output)!r}"
        assert value["lastLockResult"] == "probe-failed" and value["retryScheduled"], value
        assert app_check_count() == checks + 1, "accepted the invalid lock reply and started the second inhibitor pass"
        active()
    probe_output.unlink()
    # The lock is released as the second app inhibitor check answers.
    count = len(sleep_calls())
    for condition in ("unlock-during-inhibitors", "fail-final-status"):
        flag = base / condition
        flag.touch()
        ipc("test", "state", True, True, False)
        value = wait_for(lambda s, count=count: s["failureStreak"] or len(sleep_calls()) > count)
        assert len(sleep_calls()) == count, f"slept without fresh lock confirmation ({condition})"
        assert value["lastLockResult"] != "secure" and value["retryScheduled"], value
        flag.unlink()
        (base / "final-check-ready").unlink(missing_ok=True)
        wait_for(lambda _s, count=count: len(sleep_calls()) > count, "a fresh secure lock did not recover sleep")
        active()
        count = len(sleep_calls())
    # Activity and media can also change while the final status call is in flight.
    for event in ("input", "playback"):
        count = len(sleep_calls())
        hold_final = base / "hold-final-status"
        held_final = base / "final-status-held"
        hold_final.touch()
        ipc("test", "state", True, True, False)
        wait_for(lambda _s, held=held_final, count=count: held.exists() or len(sleep_calls()) > count)
        assert held_final.exists(), "sleep skipped the final lock status read"
        if event == "input":
            ipc("test", "input", True)
        else:
            ipc("test", "playing", True)
        hold_final.unlink()
        wait_for(lambda s: s["phase"] == "idle")
        assert len(sleep_calls()) == count, f"slept after {event} during final confirmation"
        active()
        ipc("test", "playing", False)
        held_final.unlink()
        (base / "final-check-ready").unlink()

    # Observe real signals on the private bus while the last lock call is
    # held. An acquire/release pair also invalidates the sampled permission.
    def invalidate_block_inhibited():
        subprocess.run(
            [
                "dbus-send",
                "--system",
                "--sender=org.freedesktop.login1",
                "--type=signal",
                "/org/freedesktop/login1",
                "org.freedesktop.DBus.Properties.PropertiesChanged",
                "string:org.freedesktop.login1.Manager",
                "dict:string:variant:",
                "array:string:BlockInhibited",
            ],
            env=env,
            check=True,
            timeout=2,
        )

    for release_early in (False, True):
        count = len(sleep_calls())
        hold_final.touch()
        ipc("test", "state", True, True, False)
        wait_for(lambda _s: held_final.exists())
        late_blocker = base / "block-inhibited"
        late_blocker.write_text("idle")
        invalidate_block_inhibited()
        if release_early:
            late_blocker.unlink()
            invalidate_block_inhibited()
        hold_final.unlink()
        reason = "inhibitors-changed" if release_early else "inhibited"
        value = wait_for(
            lambda s, reason=reason, count=count: s["deferredReason"] == reason or len(sleep_calls()) > count
        )
        assert len(sleep_calls()) == count, "dispatched using inhibitor evidence that changed during final lock status"
        assert value["retryScheduled"] and value["blockInhibited"] == ("" if release_early else "idle"), value
        late_blocker.unlink(missing_ok=True)
        wait_for(
            lambda _s, count=count: len(sleep_calls()) > count,
            "releasing the late idle inhibitor did not recover sleep",
        )
        active()
        held_final.unlink()
        (base / "final-check-ready").unlink()
    count = len(sleep_calls())
    hold_final.touch()
    ipc("test", "state", True, True, False)
    wait_for(lambda _s: held_final.exists())
    private_bus.stop()
    hold_final.unlink()
    value = wait_for(lambda s: "lost the logind inhibitor watch" in s["lastError"] or len(sleep_calls()) > count)
    assert len(sleep_calls()) == count and value["retryScheduled"], "dispatched after losing the inhibitor watch"
    wait_for(lambda s: "couldn't subscribe" in s["lastError"])
    assert len(sleep_calls()) == count, "dispatched with the inhibitor watch unavailable"
    private_bus = start_private_bus()
    wait_for(lambda _s: len(sleep_calls()) > count, "restored inhibitor watch did not recover sleep")
    active()
    held_final.unlink()
    (base / "final-check-ready").unlink()
    print("PASS: late idle inhibitors, release during confirmation, subscription loss and recovery")
    count = len(sleep_calls())
    write_config(lockBeforeSuspend=False)
    wait_for(lambda s: s["policy"]["lockBeforeSuspend"] is False)
    locks = len(recorded("omarchy-shell"))
    ipc("test", "state", True, True, False)
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    assert len(recorded("omarchy-shell")) == locks, "lockBeforeSuspend false must not lock"
    active()
    print(
        "PASS: missing lock, a lock that times out or one that cannot start refuses sleep with one notification and backoff; lockBeforeSuspend false skips locking"
    )
    # Sleep off on this machine (logind answers "na", as with Omarchy's
    # sleep-disabled setting): say so once per configuration, not after every
    # idle period.
    (base / "can-CanSuspend").write_text("na")
    count = len(sleep_calls())

    def unavailable_period():
        before = status()["lastEventAt"]
        ipc("test", "state", True, True, False)
        wait_for(
            lambda s: (
                s["lastEvent"] == "suspend-unavailable: " + s["policy"]["suspendAction"] and s["lastEventAt"] != before
            )
        )
        active()

    unavailable_period()
    wait_for(lambda s: notes().count("Sleep isn't available") == 1)
    unavailable_period()
    time.sleep(0.5)
    assert notes().count("Sleep isn't available") == 1, notes()
    write_config(suspendAction="suspend")
    wait_for(lambda s: s["policy"]["suspendAction"] == "suspend")
    unavailable_period()
    wait_for(lambda s: notes().count("Sleep isn't available") == 2)
    assert len(sleep_calls()) == count, "slept although no action is available"
    (base / "can-CanSuspend").unlink()
    write_config()
    wait_for(lambda s: s["policy"]["suspendAction"] == "auto")
    # Hibernation not set up: fall back to suspend and say so once.
    write_config(suspendAction="suspend-then-hibernate")
    value = wait_for(lambda s: s["actionFallback"] and s["effectiveAction"] == "suspend")
    wait_for(lambda s: "suspend-then-hibernate isn't available" in notes())
    ipc("test", "state", True, True, False)
    wait_for(lambda s: sleep_calls()[-1] == ["systemctl", "suspend"])
    active()
    # A new suspendAction gets its own notice: set to suspend and back, it
    # says so again. Once: the action probe that follows the change answers
    # after config-ready, and its answer must not say it a second time.
    write_config(suspendAction="suspend")
    wait_for(lambda s: s["policy"]["suspendAction"] == "suspend" and not s["actionFallback"])
    start = len(log_text())
    write_config(suspendAction="suspend-then-hibernate")
    assert harness.wait_for(
        lambda: " actions: " in log_text()[start:].partition(" config-ready")[2], 30, stop=stopped
    ), "no action probe answered after suspendAction changed"
    fallbacks = log_text()[start:].count(" action-fallback: ")
    assert fallbacks == 1, "suspendAction set away and back gave %d fallback notices, not 1" % fallbacks
    wait_for(lambda s: notes().count("suspend-then-hibernate isn't available") == 2)
    # A failed request is reported once and retried with backoff.
    (base / "fail-sleep").touch()
    write_config(acTimeoutSec=1800, suspendAction="suspend")
    wait_for(lambda s: s["monitors"]["acEnabled"] or s["monitors"]["batteryEnabled"])
    # On AC power a Wayland idle inhibitor keeps the AC monitor from going
    # idle too; an idle monitor would start an attempt inside this call.
    ipc("test", "state", False, True, True)
    value = wait_for(lambda s: s["monitors"]["acEnabled"])
    assert not value["monitors"]["acIdle"] and value["phase"] == "idle", value
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: s["lastError"] == "mock sleep unavailable." and s["retryScheduled"])
    assert value["failureStreak"] >= 1 and backoff_ok(value), value
    value = wait_for(lambda s: s["failureStreak"] >= 2 and s["retryScheduled"])
    assert backoff_ok(value), value
    assert notes().count("Automatic sleep failed") == 1
    # Only the first line of systemctl's error reaches status and the notification.
    bodies = [line[-1] for line in recorded("notify-send") if line[-2] == "Automatic sleep failed"]
    assert bodies == ["mock sleep unavailable. It tries again while the computer stays idle."], bodies
    assert sleep_calls()[-1] == ["systemctl", "suspend"]
    # Input resets the streak and stops the retry, even if a retry was already in flight.
    ipc("test", "input", False)
    value = wait_for(lambda s: s["phase"] == "idle", message="failing attempt did not finish after input")
    assert value["failureStreak"] == 0, ("input did not reset the failure streak", value)
    assert not value["retryScheduled"], ("input did not stop the retry", value)
    active(False)
    # Untrusted systemctl stderr (including caller-controlled inhibitor who/why):
    # leading '-' must not inject notify-send options ("--"), control/bidi chars
    # are stripped, and '&', '<', '>' are escaped for notification markup while
    # status keeps readable plain text.
    (base / "fail-sleep").write_text(
        '--icon=evil <a href="https://evil.example">click</a> & <b>bold</b>\u202e\u2066\u200f\u061c\x07\x1b.\nsecond'
    )
    ipc("test", "state", False, True, False)
    value = wait_for(
        lambda s: (
            s["lastError"] == '--icon=evil <a href="https://evil.example">click</a> & <b>bold</b>.'
            and s["retryScheduled"]
        ),
        message="control/bidi stripping or plain-text lastError failed",
    )
    wait_for(lambda _s: notes().count("Automatic sleep failed") == 2)
    last_failed = [line for line in recorded("notify-send") if line[-2] == "Automatic sleep failed"][-1]
    assert last_failed[-3] == "--", last_failed
    assert (
        last_failed[-1]
        == '--icon=evil &lt;a href="https://evil.example"&gt;click&lt;/a&gt; &amp; &lt;b&gt;bold&lt;/b&gt;. It tries again while the computer stays idle.'
    ), last_failed
    active(False)
    (base / "fail-sleep").unlink()
    # Active-user wake during a failing lock must not record a failure, arm a
    # retry, or suppress the failure alert on the next genuine idle cycle.
    lock_notes = notes().count("Screen didn't lock")
    hold.touch()
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["phase"] == "locking" and (base / "lock-requested").exists())
    ipc("test", "state", False, False, False)
    (base / "lock-reply").write_text("missing-pam")
    (base / "lock-requested").unlink()
    hold.unlink()
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["failureStreak"] == 0 and not value["retryScheduled"], value
    time.sleep(0.2)
    assert notes().count("Screen didn't lock") == lock_notes, "notified lock failure after user woke up"
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["failureStreak"] >= 1 and s["retryScheduled"])
    wait_for(
        lambda _s: notes().count("Screen didn't lock") == lock_notes + 1,
        message="wake during a failing lock suppressed the next idle cycle's failure alert",
    )
    (base / "lock-reply").unlink()
    active(False)
    # Active-user wake during a failing suspend must not record a failure, arm a
    # retry, or suppress the failure alert on the next genuine idle cycle.
    sleep_notes = notes().count("Automatic sleep failed")
    sleep_hold = base / "sleep-hold"
    sleep_held = base / "sleep-held"
    (base / "fail-sleep").touch()
    sleep_hold.touch()
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["phase"] == "suspending" and sleep_held.exists())
    ipc("test", "state", False, False, False)
    sleep_hold.unlink()
    sleep_held.unlink()
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["failureStreak"] == 0 and not value["retryScheduled"], value
    time.sleep(0.2)
    assert notes().count("Automatic sleep failed") == sleep_notes, "notified suspend failure after user woke up"
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["failureStreak"] >= 1 and s["retryScheduled"])
    wait_for(
        lambda _s: notes().count("Automatic sleep failed") == sleep_notes + 1,
        message="wake during a failing suspend suppressed the next idle cycle's failure alert",
    )
    active(False)
    (base / "fail-sleep").unlink()
    print(
        "PASS: no sleep action notifies once per configuration; unavailable action falls back to suspend with a notification, once more after suspendAction is set away and back; failed sleep sanitizes/escapes stderr and notifies once with -- and backoff; wake during failing lock/suspend does not suppress the next idle cycle's alert"
    )

    # A sleep request that never ends: the watchdog stops it and reports it
    # once (the killed request's exit changes nothing).
    def log_count(text):
        return (base / "runtime.log").read_text().count(text)

    # The sleep requests and their outcomes logged since `start` (a log offset).
    def settles(start):
        text = (base / "runtime.log").read_text()[start:]
        out = []
        for line in text.splitlines():
            if " suspend-request: " in line:
                out.append("request")
            elif " suspend-error: " in line or " resume: " in line:
                out.append("settled")
        return out

    hang_from = len((base / "runtime.log").read_text())
    (base / "hang-sleep").touch()
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["phase"] == "suspending" and s["suspendRunning"])
    value = wait_for(
        lambda s: "didn't finish within 4 seconds" in s["lastError"] and s["phase"] == "idle" and s["retryScheduled"]
    )
    assert value["failureStreak"] >= 1 and backoff_ok(value), value
    (base / "hang-sleep").unlink()
    # The killed request ends: SIGKILL is reaped asynchronously, so it may
    # still show as running in the first status after the report.
    wait_for(lambda s: not s["suspendRunning"], 10)
    wait_for(lambda s: s["phase"] == "idle" and s["failureStreak"] == 0 and s["lastError"] == "")
    active(False)
    # Each request settles once: a killed request's exit adds no second report.
    # (On a slow machine a retry can hang too before the test sees the first.)
    events = settles(hang_from)
    assert len(events) >= 4 and events == ["request", "settled"] * (len(events) // 2), events
    assert log_count("suspend-error: systemctl suspend didn't finish") >= 1 and len(sleep_calls()) >= count + 2
    # A sleep command that can't start (no exited()) ends the attempt too.
    systemctl = bin_dir / "systemctl"
    systemctl.chmod(0o644)
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: "couldn't start" in s["lastError"] and s["phase"] == "idle" and s["retryScheduled"])
    assert value["failureStreak"] == 1 and len(sleep_calls()) == count, value
    assert log_count("suspend-error: systemctl suspend couldn't start") == 1
    systemctl.chmod(0o755)
    wait_for(
        lambda s: (
            len(sleep_calls()) >= count + 1
            and s["phase"] == "idle"
            and s["failureStreak"] == 0
            and s["lastError"] == ""
        )
    )
    active(False)
    print("PASS: a hung or unstartable sleep command ends the attempt with one report and a retry")

    # A command that prints more than the service keeps of its output (4096
    # characters) gives no answer, even when all it printed would read as one:
    # a flooded command prints its usual answer, then 8192 blank characters
    # that every reader skips. The check after it reads only its own output.
    def flood(name):
        return base / ("flood-" + name)

    # The logind inhibitor check: sleep waits, says why and asks again.
    flood("inhibit-timeout").touch()
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["retryScheduled"])
    assert value["lastError"] == "Couldn't check logind inhibitors: busctl printed more than 4096 characters", value
    assert len(sleep_calls()) == count, "slept on an inhibitor reply cut at the bound"
    flood("inhibit-timeout").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    value = wait_for(lambda s: s["phase"] == "idle")
    assert value["lastError"] == "", value
    active(False)
    # busctl's error output: a failed check shows its own, not the one the
    # failed checks before it left behind.
    (base / "inhibitor-fail").write_text("Access denied")
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: s["deferredReason"] == "inhibitor-check-failed" and s["retryScheduled"])
    assert (
        value["lastError"] == "Couldn't check logind inhibitors: Failed to get property BlockInhibited: Access denied"
    ), value
    (base / "inhibitor-fail").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active(False)
    # The action probe: no answer for any action, as when it can't start; the
    # attempt goes on and systemctl decides.
    flood("probe-timeout").touch()
    count = len(sleep_calls())
    start = len(log_text())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: len(sleep_calls()) >= count + 1 and s["phase"] == "idle")
    assert value["actionSupport"] == {}, value
    logged = log_text()[start:]
    assert " actions-error: the action probe printed more than 4096 characters" in logged, logged
    flood("probe-timeout").unlink()
    active(False)
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: len(sleep_calls()) >= count + 1 and s["phase"] == "idle")
    assert value["actionSupport"].get("suspend") == "yes", ("the probe after a cut reply got no answer", value)
    active(False)
    # The lock: no secure lock, so no sleep; the usual report and a retry.
    flood("lock-timeout").touch()
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = wait_for(lambda s: s["lastLockResult"] == "output-too-long" and s["phase"] == "idle")
    assert value["lastError"] == "The screen did not lock (output-too-long)" and value["retryScheduled"], value
    assert len(sleep_calls()) == count, "slept on a lock reply cut at the bound"
    flood("lock-timeout").unlink()
    wait_for(lambda s: len(sleep_calls()) >= count + 1)
    active(False)
    # systemctl's error output: status shows its first line, and the next
    # failure its own.
    (base / "fail-sleep").write_text("flood")
    ipc("test", "state", False, True, False)
    wait_for(lambda s: s["lastError"] == "mock sleep refused." and s["retryScheduled"])
    (base / "fail-sleep").write_text("")
    wait_for(
        lambda s: s["lastError"] == "mock sleep unavailable." and s["retryScheduled"],
        message="the next failure shows the error of the one before",
    )
    (base / "fail-sleep").unlink()
    wait_for(lambda s: s["phase"] == "idle" and s["failureStreak"] == 0 and s["lastError"] == "")
    active(False)
    # The Stay awake read: the state stays unknown, so sleep stays off.
    # Unrelated indicator directory writes keep stayAwakeStateKnown true while
    # re-probing, so IdleMonitor is not disarmed/re-armed on unrelated writes.
    state_reads = base / "state-reads"
    for write_op in (
        lambda: (state_dir.mkdir(parents=True, exist_ok=True), (state_dir / "unrelated").touch()),
        lambda: (state_dir / "unrelated").unlink(),
    ):
        arms = int(ipc("test", "arms"))
        before_reads = len(state_reads.read_text()) if state_reads.exists() else 0
        write_op()
        assert harness.wait_for(
            lambda before_reads=before_reads: state_reads.exists() and len(state_reads.read_text()) > before_reads,
            30,
            stop=stopped,
        ), "indicator directory write was not observed after missing startup indicators directory"
        wait_for(lambda s: s["enabled"] and s["stayAwake"] is False)
        assert int(ipc("test", "arms")) == arms, "unrelated indicator write reset stayAwakeStateKnown and re-armed"
    flood("omarchy").touch()
    (state_dir / "refresh").touch()
    value = wait_for(lambda s: s["stayAwake"] is None and s["lastError"] != "")
    assert not value["enabled"] and value["lastError"] == "Error: idle status printed more than 4096 characters", value
    flood("omarchy").unlink()
    (state_dir / "refresh").unlink()
    wait_for(lambda s: s["enabled"] and s["stayAwake"] is False and s["lastError"] == "")
    print(
        "PASS: a reply past the 4096-character bound is no answer, and the next check reads its own: an inhibitor check defers, an action probe answers for no action, a lock is not secure, a Stay awake read keeps sleep off; systemctl's error past the bound shows its first line, the next failure its own; a failed inhibitor check shows its own error"
    )
    # Recreating indicators/stay-awake even after indicators/ was absent at
    # startup or removed at runtime is detected without restarting the shell.
    shutil.rmtree(state_dir)
    wait_for(lambda _s: state_dir.is_dir(), message="removed indicators directory was not re-established")
    awake = state_dir / "stay-awake"
    awake.touch()
    wait_for(lambda s: s["stayAwake"] is True and not s["enabled"])
    # notify-send runs detached; give it a moment to record the call.
    wait_for(lambda s: "Stay awake enabled" in notes())
    count = len(sleep_calls())
    ipc("test", "state", False, True, False)
    value = status()
    assert not value["monitors"]["acEnabled"] and not value["monitors"]["acIdle"] and value["phase"] == "idle", value
    assert len(sleep_calls()) == count
    ipc("test", "state", False, False, False)
    awake.unlink()
    wait_for(lambda s: s["stayAwake"] is False and s["enabled"])
    write_config(acTimeoutSec="1800")
    wait_for(lambda s: not s["configValid"] and not s["enabled"] and "acTimeoutSec" in s["lastError"])
    ipc("test", "state", False, True, False)
    value = status()
    monitors = value["monitors"]
    assert not (monitors["batteryEnabled"] or monitors["acEnabled"] or monitors["batteryIdle"] or monitors["acIdle"]), (
        value
    )
    assert value["phase"] == "idle" and len(sleep_calls()) == count, value
    ipc("test", "state", False, False, False)
    write_config(acTimeoutSec=1800)
    wait_for(lambda s: s["configValid"] and s["enabled"])
    (base / "bad-state").touch()
    (state_dir / "refresh").touch()
    wait_for(lambda s: s["stayAwake"] is None and not s["enabled"] and "SyntaxError" in s["lastError"])
    (base / "bad-state").unlink()
    (state_dir / "refresh").unlink()
    wait_for(lambda s: s["enabled"])
    omarchy = bin_dir / "omarchy"
    omarchy.chmod(0o644)
    (state_dir / "refresh").touch()
    wait_for(lambda s: s["stayAwake"] is None and not s["enabled"] and "couldn't start" in s["lastError"])
    omarchy.chmod(0o755)
    (state_dir / "refresh").unlink()
    wait_for(lambda s: s["enabled"] and s["stayAwake"] is False and s["lastError"] == "")
    # A status command that hangs is stopped at its deadline and said so,
    # also one that ignores SIGTERM; sleep stays off until a read succeeds.
    for hang in ("", "stubborn"):
        (base / "hang-state").write_text(hang)
        (state_dir / "refresh").touch()
        value = wait_for(lambda s: s["stayAwake"] is None and s["lastError"] != "")
        assert (
            not value["enabled"] and value["lastError"] == "omarchy toggle idle status didn't finish within 2 seconds"
        ), value
        (base / "hang-state").unlink()
        (state_dir / "refresh").unlink()
        wait_for(lambda s: s["enabled"] and s["stayAwake"] is False and s["lastError"] == "")
    # Stay awake turned on while a read is running is not lost: that read took
    # its answer before the change, so the service reads once more. Other tools
    # write to the same indicators directory and start reads too. The hold
    # files live in $HOME: a file in the watched directory would start reads.
    state_hold = base / "state-hold"
    state_held = base / "state-held"

    def queued():
        return ipc("test", "stayAwakeQueued") == "true"

    # One try; returns why it proved nothing, or None when it did.
    def change_during_read():
        start = len(log_text())
        state_hold.touch()
        # Started through the test's IPC handler, not a file event: one write
        # can give more than one event, and a later one would queue a read
        # before the test changes anything.
        ipc("test", "readStayAwake")
        assert harness.wait_for(state_held.exists, 30, stop=stopped), "the Stay awake read never started"
        # The read now holds its answer "false"; nothing may be queued yet.
        if queued():
            reason = "a read was already queued"
        else:
            awake.touch()
            # Wait until the change is queued behind the held read. The read
            # has a deadline (2 s here): a read stopped before the change was
            # queued ends the try.
            result = harness.wait_for(
                lambda: (
                    "queued"
                    if queued()
                    else "deadline"
                    if "idle-state-error: omarchy toggle idle status didn't finish" in log_text()[start:]
                    else None
                ),
                30,
                stop=stopped,
            )
            assert result, "a Stay awake change during a read was never queued"
            reason = None if result == "queued" else "the change was not queued before the read's deadline"
        state_hold.unlink()
        state_held.unlink()
        if reason is None:
            wait_for(
                lambda s: s["stayAwake"] is True and not s["enabled"],
                message="a Stay awake change during a read was lost",
            )
        awake.unlink(missing_ok=True)
        wait_for(lambda s: s["stayAwake"] is False and s["enabled"] and s["lastError"] == "")
        return reason

    tries = []
    while len(tries) < 3 and (reason := change_during_read()) is not None:
        tries.append(reason)
    assert len(tries) < 3, "no try changed Stay awake during a held read: " + str(tries)
    write_config(batteryTimeoutSec=None, acTimeoutSec=None)
    wait_for(lambda s: s["configValid"] and not s["enabled"] and s["policy"]["batteryTimeoutSec"] is None)
    for battery in (True, False):
        ipc("test", "state", battery, True, False)
        value = status()
        monitors = value["monitors"]
        assert not (
            monitors["batteryEnabled"] or monitors["acEnabled"] or monitors["batteryIdle"] or monitors["acIdle"]
        ), value
    assert len(sleep_calls()) == count
    ipc("test", "state", False, False, False)
    # Inert plugin: Stay awake changes are not announced.
    before = len(notes())
    awake.touch()
    wait_for(lambda s: s["stayAwake"] is True)
    awake.unlink()
    wait_for(lambda s: s["stayAwake"] is False)
    assert len(notes()) == before, "an inert plugin must not notify"
    # A misspelled key keeps its default; status and the log list it.
    write_config(batterytimeoutSec=None)
    value = wait_for(lambda s: s["configValid"] and s["unknownKeys"] == ["batterytimeoutSec"])
    assert value["policy"]["batteryTimeoutSec"] == 900, value
    wait_for(lambda s: "config-unknown-keys: batterytimeoutSec" in (base / "runtime.log").read_text())
    print(
        "PASS: Stay awake (announced only when active), invalid configuration/state, a status command that cannot start or hangs (also ignoring SIGTERM), a Stay awake change during a read is not lost, disabled timeouts"
    )
    # The chassis probe runs once per start. One that hangs, fails, can't run
    # hostnamectl or can't start at all leaves the chassis unknown (not a
    # laptop) and says why; a laptops-only policy stays off. Of a failure's
    # error output, status shows the first line, cut at 200 characters, also
    # from output longer than the service keeps. A
    # hung hostnamectl is stopped at the deadline, also one that ignores
    # SIGTERM: it doesn't outlive the probe. A SIGKILL from elsewhere ends
    # the probe like the deadline's own SIGKILL, but before the deadline it
    # is a failure.
    write_config()
    hostnamectl = bin_dir / "hostnamectl"
    chassis_pid = base / "chassis-pid"

    def ended(pid):
        # A zombie has ended; only its new parent hasn't reaped it yet.
        try:
            return pathlib.Path("/proc/%s/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    for setup, expected in [
        (lambda: (base / "hang-chassis").touch(), "hostnamectl chassis didn't finish within 2 seconds"),
        (lambda: (base / "hang-chassis").write_text("stubborn"), "hostnamectl chassis didn't finish within 2 seconds"),
        (lambda: (base / "chassis-killed").touch(), "hostnamectl chassis failed"),
        (lambda: (base / "chassis-error").touch(), "\U0001f634" * 199 + "…"),
        (lambda: hostnamectl.chmod(0o644), "hostnamectl chassis couldn't start"),
        (lambda: chassis_timeout.chmod(0o644), "hostnamectl chassis couldn't start"),
        (hostnamectl.unlink, "hostnamectl chassis couldn't start"),
    ]:
        process.stop()
        (base / "hang-chassis").unlink(missing_ok=True)
        (base / "chassis-killed").unlink(missing_ok=True)
        (base / "chassis-error").unlink(missing_ok=True)
        chassis_pid.unlink(missing_ok=True)
        hostnamectl.chmod(0o755)
        chassis_timeout.chmod(0o755)
        setup()
        process = hostenv.ProcessGroup(["qs", "-p", str(app), "--no-color"], env=env, stdout=log, stderr=log)
        value = wait_for(lambda s: s["chassisLoaded"] and s["stayAwake"] is False)
        assert value["chassis"] == "unknown" and not value["isLaptop"] and not value["enabled"], value
        assert value["lastError"] == expected, value
        if (base / "hang-chassis").exists():
            pid = chassis_pid.read_text().strip()
            assert harness.wait_for(lambda pid=pid: ended(pid), 5), "hostnamectl %s still runs" % pid
    print(
        "PASS: a chassis probe that hangs (also ignoring SIGTERM), is killed before its deadline, fails, cannot run hostnamectl or cannot start is reported, its error output bounded, and keeps a laptops-only policy off; a hung hostnamectl is stopped"
    )
    # The failed chassis check (hostnamectl is gone) has its own place in
    # lastError: a sleep attempt, which laptopsOnly false allows, doesn't
    # erase it. While it keeps a laptops-only policy off it comes first;
    # otherwise the newer error of the last attempt does.
    write_config(laptopsOnly=False)
    wait_for(lambda s: s["enabled"] and s["lastError"] == "hostnamectl chassis couldn't start")
    (base / "fail-sleep").touch()
    ipc("test", "state", True, True, False)
    wait_for(
        lambda s: s["lastError"] == "mock sleep unavailable." and s["phase"] == "idle",
        message="the failed attempt's error is hidden behind a chassis error that keeps nothing off",
    )
    write_config()
    value = wait_for(lambda s: s["policy"]["laptopsOnly"] and not s["enabled"])
    assert value["lastError"] == "hostnamectl chassis couldn't start", (
        "a laptops-only policy is off, but lastError doesn't say why",
        value,
    )
    ipc("test", "state", True, False, False)
    (base / "fail-sleep").unlink()
    print(
        "PASS: a failed chassis check stays in lastError after a sleep attempt, first while it keeps a laptops-only policy off"
    )
    # A failed chassis check (systemd-hostnamed slow or not up yet at login)
    # is asked again after 1, 5 and 15 minutes, then no more; one that
    # answers ends the retries. The test fires each retry once it is due, so
    # nothing waits for minutes.
    hostnamectl.write_text(command)
    hostnamectl.chmod(0o755)
    chassis_failures = base / "chassis-failures"

    def chassis_retry():
        return ipc("test", "chassisRetry")

    def fire_chassis_retry():
        assert ipc("test", "fireChassisRetry") == "ok", "no chassis check was due"

    # It fails at shell start and answers when asked again: a laptops-only
    # policy turns on without a shell restart, and no retry is left. An
    # unavailable suspendAction whose actionChoice was evaluated while
    # sleepActive was false still shows its fallback notice once chassis
    # answers and sleepActive turns true.
    process.stop()
    write_config(suspendAction="hibernate")
    hib_notes = notes().count("hibernate isn't available")
    chassis_failures.write_text("1")
    process = hostenv.ProcessGroup(["qs", "-p", str(app), "--no-color"], env=env, stdout=log, stderr=log)
    value = wait_for(
        lambda s: s["chassisLoaded"] and s["configValid"] and s["stayAwake"] is False and s["actionSupport"]
    )
    assert not value["enabled"] and value["actionFallback"], value
    assert value["lastError"] == "Could not get property: Connection timed out", value
    assert notes().count("hibernate isn't available") == hib_notes, "inert policy notified action fallback"
    assert chassis_retry() == "60000", "a failed chassis check is not asked again after a minute: " + chassis_retry()
    fire_chassis_retry()
    value = wait_for(lambda s: s["isLaptop"], message="the chassis check asked again didn't count")
    assert value["enabled"] and value["chassis"] == "laptop", value
    assert value["lastError"] == "", ("the error stayed after a chassis check answered", value)
    assert chassis_retry() == "none", "a chassis check that answered left a retry"
    wait_for(
        lambda _s: notes().count("hibernate isn't available") == hib_notes + 1,
        5,
        message="unavailable suspendAction fallback notice was skipped when sleepActive turned true after actionChoice",
    )
    write_config()
    # It fails at start, then gives a reply past the bound, then another
    # error, then answers: a reply past the bound fails like any other, its
    # start not read as the chassis, and each check reads only its own output.
    process.stop()
    chassis_failures.write_text("1")
    process = hostenv.ProcessGroup(["qs", "-p", str(app), "--no-color"], env=env, stdout=log, stderr=log)
    value = wait_for(lambda s: s["chassisLoaded"] and s["configValid"] and s["stayAwake"] is False)
    assert value["lastError"] == "Could not get property: Connection timed out", value
    flood("chassis-timeout").touch()
    fire_chassis_retry()
    value = wait_for(lambda s: s["lastError"] != "Could not get property: Connection timed out")
    assert value["chassis"] == "unknown" and not value["isLaptop"] and not value["enabled"], value
    assert value["lastError"] == "hostnamectl chassis printed more than 4096 characters", value
    flood("chassis-timeout").unlink()
    (base / "chassis-error").touch()
    fire_chassis_retry()
    wait_for(
        lambda s: s["lastError"] == "\U0001f634" * 199 + "…",
        message="a chassis check asked again shows the error of an earlier one",
    )
    (base / "chassis-error").unlink()
    fire_chassis_retry()
    value = wait_for(lambda s: s["isLaptop"], message="the chassis check after a cut reply didn't count")
    assert value["enabled"] and value["lastError"] == "", value
    # It never answers: asked again after 1, 5 and 15 minutes, then no more.
    # Here the retries can't even start, and each one is still followed by
    # the next.
    process.stop()
    chassis_failures.write_text("1")
    start = len(log_text())
    process = hostenv.ProcessGroup(["qs", "-p", str(app), "--no-color"], env=env, stdout=log, stderr=log)
    wait_for(lambda s: s["chassisLoaded"] and s["configValid"] and s["stayAwake"] is False)
    chassis_timeout.chmod(0o644)
    for due in ("60000", "300000", "900000"):
        assert chassis_retry() == due, "the next chassis check is not due in %s ms: %s" % (due, chassis_retry())
        errors = log_text()[start:].count(" chassis-error: ")
        fire_chassis_retry()
        assert harness.wait_for(
            lambda errors=errors: log_text()[start:].count(" chassis-error: ") > errors, 30, stop=stopped
        ), "a chassis check asked again that couldn't start never ended"
    assert chassis_retry() == "none", "a chassis check was asked again after three retries"
    value = status()
    assert not value["enabled"] and value["lastError"] == "hostnamectl chassis couldn't start", value
    chassis_timeout.chmod(0o755)
    print(
        "PASS: a failed chassis check is asked again after 1, 5 and 15 minutes, then no more, also when a retry can't start; one that answers turns a laptops-only policy on and ends the retries; a reply past the bound fails the same way, and each check asked again reads its own output"
    )
    runtime_log = (base / "runtime.log").read_text()
    hostenv.check(env, runtime_log)
    # A script error in a handler would leave an attempt stuck mid-phase.
    assert not [line for line in runtime_log.splitlines() if "ReferenceError" in line or "TypeError" in line], (
        runtime_log
    )
    passed = True
finally:
    process.stop()
    private_bus.stop()
    log.close()
    shutil.rmtree(sockets, ignore_errors=True)
    if passed:
        shutil.rmtree(base)
    else:
        print("Runtime evidence:", base)
        print((base / "runtime.log").read_text()[-3000:])
