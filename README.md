# Foamy Idle Suspend

Automatic sleep for Omarchy, with separate idle timeouts for battery and AC power.
By default, laptops suspend after 15 minutes idle on battery and do not
sleep automatically on AC. The default action is `auto`: suspend-then-hibernate
when hibernation is set up, otherwise plain suspend. Before sleeping the
plugin locks the screen and waits until the lock is secure, and it waits while
music or video is playing.

## Install

```sh
omarchy plugin add https://github.com/foamrider/foamy-idle-suspend.git --enable
```

Requires Omarchy 4.5 or 4.6. This is a background
service with no bar widget.
Disable any previous automatic sleep plugin so only one sleep service runs.

## Configuration

Edit the `foamy.idle-suspend` entry in the `plugins` array of
`~/.config/omarchy/shell.json`. Keep the file's other entries and `version: 1`.
Settings go directly on the entry, without a `config` object:

```json
{
  "id": "foamy.idle-suspend",
  "batteryTimeoutSec": 900,
  "acTimeoutSec": null,
  "laptopsOnly": true,
  "suspendAction": "auto",
  "pauseForMedia": true,
  "lockBeforeSuspend": true
}
```

All settings are optional. The example shows their defaults, so an entry
containing only `"id": "foamy.idle-suspend"` has the same behavior.

| Setting | Default | Meaning |
| --- | --- | --- |
| `batteryTimeoutSec` | `900` | Idle seconds before sleeping while UPower reports battery power. |
| `acTimeoutSec` | `null` | Idle seconds before sleeping while UPower reports AC power. |
| `laptopsOnly` | `true` | Require `hostnamectl chassis` to report `laptop`. It is asked when the shell starts; if it fails, can't start or gives no answer within 30 seconds, the computer counts as not a laptop and status shows why in `lastError`. After a failure it is asked again in 1 minute, after a second failure in 5 minutes and after a third in 15 minutes; after a fourth, only a shell restart asks again. An answer ends the retries and clears the error. Set `false` to allow desktops and other chassis types. |
| `suspendAction` | `"auto"` | The systemd sleep action to run when the active timeout expires. `"auto"` picks one on each attempt (see below). |
| `pauseForMedia` | `true` | Wait while any MPRIS player (music, video, podcast, browser tab) is playing. Paused players do not count. |
| `lockBeforeSuspend` | `true` | Lock the screen and wait until the lock reports it is secure before sleeping. If it cannot lock, it does not sleep. |

For either timeout:

- **Omitted:** use its default.
- **`null`:** disable automatic sleep for that power source.
- **Positive integer:** timeout in seconds, from `1` to `2147483`.
- **`0`, negative numbers, fractions, or strings:** configuration error.

Use JSON `null`, not the string `"null"`. The two timeouts are independent;
setting one to `null` does not disable the other. Only the monitor for the
current power source is enabled. Timeout seconds refer to user inactivity,
not time since the screensaver started or the screen locked.

### Examples

Sleep after 10 minutes on battery or 30 minutes on AC, using ordinary suspend:

```json
{
  "id": "foamy.idle-suspend",
  "batteryTimeoutSec": 600,
  "acTimeoutSec": 1800,
  "suspendAction": "suspend"
}
```

Allow a desktop to suspend after 30 minutes idle on AC:

```json
{
  "id": "foamy.idle-suspend",
  "batteryTimeoutSec": null,
  "acTimeoutSec": 1800,
  "laptopsOnly": false,
  "suspendAction": "suspend"
}
```

Set **both timeouts to `null`** to pause all automatic sleep while keeping the
plugin loaded. Remove its entry from `plugins` to disable the plugin itself.

### Sleep actions

| `suspendAction` | Behavior |
| --- | --- |
| `"auto"` | `suspend-then-hibernate` when logind reports `CanSuspendThenHibernate` = `yes` (hibernation set up with swap and resume, for example by `omarchy-hibernation-setup`), otherwise `suspend`. Checked again before every sleep, so it follows swap changes. |
| `"suspend"` | Suspend to memory. |
| `"hibernate"` | Save the session to disk and power down. |
| `"hybrid-sleep"` | Save the session to disk, then suspend to memory. |
| `"suspend-then-hibernate"` | Suspend first, then hibernate according to systemd's sleep policy. |

This plugin does not configure swap, hibernation support, or systemd's
hibernation delay. Before every sleep it asks logind which actions are available.
An explicitly chosen action the machine cannot run (for example
`suspend-then-hibernate` without `omarchy-hibernation-setup`) falls back to
`suspend` with a notification, once until `suspendAction` changes. `"auto"` never notifies: it simply uses what
the machine supports. Status reports `effectiveAction` (the action the next sleep
uses), `autoAction` (what `"auto"` resolved to, or `null` for an explicit
action), `actionFallback` and `actionSupport`. Configurations that set
`"suspend"` explicitly keep plain suspend.

When the configured idle timeout expires, the plugin:

1. waits while media is playing (`pauseForMedia`) or while an application holds
   a logind `idle` or `sleep` block inhibitor (`systemd-inhibit`). A check
   that fails or gets no answer counts as no answer, not as "no inhibitor":
   the plugin waits, reports it in status (`deferredReason`
   `inhibitor-check-failed`, `lastError`) and checks again while the computer
   stays idle (after a minute, or the failure backoff below). On Omarchy 4.6
   it then asks the stock idle service (`omarchy-shell idle status`) for apps
   holding an `org.freedesktop.ScreenSaver` inhibit, and waits the same way
   while any does (`deferredReason` `app-inhibited`) or while that check fails
   or gets no answer within 5 seconds (`app-inhibitor-check-failed`);
2. locks the screen through the public lock interface (`omarchy-shell lock lock`,
   answered by the stock lock or a replacement such as Foamy Lock) and waits up
   to about ten seconds for `omarchy-shell lock status` to report `secure`
   (`lockBeforeSuspend`). The plugin performs this check independently of
   Omarchy's own lock-before-sleep service;
3. checks media and both kinds of inhibitor again (they may have started while
   the screen was locking), confirms the lock is still secure, and calls
   `systemctl` with the selected sleep action. The lock status must be a
   complete JSON object within 1 MiB. With `lockBeforeSuspend: false` the inhibitors are checked once,
   right before that call.

During an attempt the plugin subscribes to logind inhibitor changes before
reading `BlockInhibited`. If it observes a change before dispatch, it drops
that attempt and retries while still idle. If the subscription fails to start,
ends early, or exceeds its 65,536-character output budget, sleep also waits. Thus the final lock confirmation can remain the last external check.

Logind checks sleep inhibitors when handling an explicit sleep request. Its
idle inhibitors apply to logind's own automatic idle action. The plugin
enforces idle and app inhibitors itself. The lock service, inhibitor service
and sleep request have separate interfaces. A change after a check, or a
signal still in transit at dispatch, can fall between them.

If the lock or the sleep request fails (including a `systemctl` that can't
start, or one still running after a minute awake; time asleep doesn't count),
a notification says so once, and the plugin tries again while the computer stays idle: after two minutes, then
four and eight, and every fifteen minutes after that. After a successful request it also checks again a minute
later, so a wake without input (an RTC alarm, a USB device, the lid) does not
leave the computer awake on battery. Any input stops the retries. Enabling the plugin enables this automatic policy;
it does not ask for confirmation at each timeout. System authorization rules
still apply to the sleep request, and it never asks for a password
(`systemctl --no-ask-password`): a request that needs authentication fails and
is reported like any other failure, since nobody is there to answer a prompt
behind the lock.

### Applying settings

Edits to `shell.json` reload automatically. Missing options use defaults;
invalid options, an unreadable file, or a file larger than 1 MiB pause
automatic sleep and report an error. A malformed override never silently enables a different sleep policy.
Keys on the entry that aren't settings (a typo such as `batterytimeoutSec`
leaves `batteryTimeoutSec` at its default) don't make it invalid; status lists
up to eight names as `unknownKeys`, and the shell log names them (`config-unknown-keys`).
Each name takes at most 200 characters on one line. A final `…` marks additional names.
Writes that do not change this plugin's settings (bar edits, other plugins) do
not restart the idle countdown. A file that is momentarily not JSON at all,
as when a tool rewrites it in place (`jq … > shell.json`), keeps the settings
in force and is read again after about 250 ms; only if it is still unreadable
then does the error apply.
For local source edits or a manually linked installation, run
`omarchy restart shell` after changing plugin code.

Omarchy's **Stay awake** toggle, Wayland idle inhibitors (video players and
browsers playing video), logind block inhibitors, MPRIS playback and, on
Omarchy 4.6, apps that call `org.freedesktop.ScreenSaver.Inhibit` pause
automatic sleep. Omarchy 4.6's idle service owns that D-Bus name and lists
those apps in its status; status here shows its answer as `appInhibitorState`
and `appInhibitors`. On Omarchy 4.5 nothing owns the name, so those calls
reach nobody and the check reads `unsupported`; with the stock idle service
not loaded it reads `no-idle-service`. In both cases sleep goes ahead. When the plugin would put this computer to sleep, it also shows a
notification when Stay awake changes. While the Stay awake state can't be read
(`omarchy toggle idle status` fails or takes longer than 5 seconds), automatic
sleep stays off and status shows why in `lastError`.
Screensaver and lock timings remain under stock `idle.screensaver` and
`idle.lock`. Keep Omarchy's idle and lock services enabled; locking before sleep
remains the responsibility of Omarchy's existing sleep/lock setup.

## Status

```sh
omarchy-shell foamy.idle-suspend status
```

Status includes the effective policy and sleep action, configuration validity
and `unknownKeys`,
chassis, power source, Stay awake state, enabled monitors, whether media is
playing, the current attempt (`phase`, `deferredReason`, `lastLockResult`,
`failureStreak`, `retryScheduled`), the last inhibitor checks
(`blockInhibited`, `appInhibitorState`, `appInhibitors`) and the latest error. The service keeps at
most 4096 characters of what each command prints (65536 of the idle status,
which lists app inhibitors), and a check whose reply is longer counts as
failed. On Omarchy 4.5 the call is answered over the shell socket. `enabled`
means a sleep monitor is currently enabled, so it is `false` on AC with the
default settings, on a desktop with `laptopsOnly: true`, or while Stay awake
is enabled. The `debug` method returns the same data.

## Development

`kit/` holds shared components copied from [foamy-kit](https://github.com/foamrider/foamy-kit); edit them there, not here.

The plugin is independent of other Foamy plugins and works with the stock bar.
It reads the same `~/.config/omarchy/shell.json` path as the stock shell because
the restricted service API does not expose plugin entries. Runtime dependencies
are Omarchy, Quickshell with Wayland, UPower and MPRIS, systemd (`systemctl`,
`busctl`), `jq`, `omarchy-shell`, and `notify-send`; no additional runtime package
is required on standard Omarchy.

```sh
mise install              # once: the pinned linters and formatters
tests/validate.sh         # kit-check, plugin validate, linters, formatters, tests/suite.sh
tests/validate.sh --ci    # what CI runs: no Quickshell, no Omarchy host
tests/suite.sh            # just the tests: node, runtime.py, the kit's i18n check
```

The runtime test and the language check import the harness from a foamy-kit
checkout (`FOAMY_KIT`, default `~/GitHub/Personal/foamy-kit`).
The runtime test targets Omarchy 4.5 and loads the installed
`/usr/share/omarchy/shell/Commons`; set `FOAMY_TEST_COMMONS` to another Omarchy
`shell/Commons` directory to run it against that tree.

The runtime test uses a temporary home with mocked power, idle events, and
system commands (bash stand-ins reached by absolute path). A private D-Bus
daemon delivers synthetic logind inhibitor changes to the real subscription. It tests real Quickshell configuration watching and process
handling, including invalid settings, failed, hung and unstartable sleep
requests, status commands that can't start, and commands that print more than
the service keeps. It requires
local IPC socket access and never suspends the machine. Actual compositor idle
delivery and physical suspend/resume need separate validation on a target machine.

## Remove

```sh
omarchy plugin remove foamy.idle-suspend
```

Removal stops this plugin's automatic sleep policy. Omarchy's stock lock and
screensaver services remain responsible for their own timers. This does not
undo an already requested sleep action or change systemd's sleep configuration.

Omarchy manages the plugin entry in `shell.json`. Packages and data outside
the plugin directory are retained unless you remove them separately.

## License

Licensed under [MIT](LICENSE).

Provided **as is**, without warranty or guaranteed support. Use at your own risk.

## Language

Notifications follow **Omarchy → Setup → Language** (English and Norwegian
catalogs; missing translations fall back to English). The plugin does not set or
override the Omarchy language.
