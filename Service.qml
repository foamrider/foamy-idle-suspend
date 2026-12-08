pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Services.Mpris
import Quickshell.Services.UPower
import Quickshell.Wayland
import "kit"
import "Policy.js" as Policy

Item {
  id: root

  // Injected by omarchy-shell's service loader.
  property var shell: null

  property var configuration: ({
      valid: false,
      settings: Policy.defaults(),
      error: "Loading shell.json"
    })
  readonly property var policy: configuration.settings
  readonly property var batteryTimeoutSeconds: policy.batteryTimeoutSec
  readonly property var acTimeoutSeconds: policy.acTimeoutSec
  readonly property string configPath: Quickshell.env("HOME") + "/.config/omarchy/shell.json"
  readonly property string stayAwakeParentDir: Quickshell.env("HOME") + "/.local/state/omarchy"
  readonly property string stayAwakeStateDir: stayAwakeParentDir + "/indicators"
  readonly property bool idleEnabled: stayAwakeStateKnown && !lastStayAwake
  property bool stateRefreshPending: false
  // Deadline for `omarchy toggle idle status` (it normally answers in tens
  // of milliseconds); a hung read would otherwise keep sleep off silently.
  readonly property int stayAwakeTimeoutSec: 5
  // Deadline for each `hostnamectl chassis` check (see checkChassis).
  // Longer than hostnamectl's own 25 s D-Bus call timeout, so a slow
  // systemd-hostnamed at login still answers; it stops only a probe that
  // would never end and keep a laptops-only policy off without a reason.
  readonly property int chassisTimeoutSec: 30
  // A failed chassis check keeps a laptops-only policy off, and
  // systemd-hostnamed can be slow or not up yet at login. So the check runs
  // again 1 minute after the first failure, 5 minutes after the second and
  // 15 minutes after the third; after the fourth, not until the shell
  // restarts. A check that answers ends the retries.
  readonly property var chassisRetryDelaysMs: [60000, 300000, 900000]
  property int chassisRetries: 0
  // Deadline for the logind inhibitor check; busctl normally answers at once.
  readonly property int inhibitorTimeoutSec: 3
  // Deadline for the app inhibitor check (`omarchy-shell idle status`). It
  // answers in milliseconds; omarchy-shell gives up on the shell's socket
  // after 2 seconds and on its qs ipc fallback after 2 more.
  readonly property int appInhibitorTimeoutSec: 5
  // The most the app inhibitor check keeps of the idle status. Without apps
  // it is about 600 characters; each app adds its name and reason, which the
  // idle service caps only at 4096 characters each. A longer reply is no
  // answer, so sleep waits as it does for a failed check.
  readonly property int appInhibitorOutputLimit: 65536
  // The most each check keeps of a command's stdout or stderr, in UTF-16
  // units (FoamyBoundedCollector). Every reply is a line or a few short ones
  // (a chassis word, a small JSON object, four logind answers, one lock
  // word), and an error shows at most the first 200 characters of its first
  // line (Policy.errorLine), 400 units: 4096 keeps all of that. A reply cut
  // at the bound is never read as an answer.
  readonly property int outputLimit: 4096
  readonly property bool suspendAllowed: Policy.allowed(policy, configuration.valid, chassisLoaded, isLaptop, idleEnabled)
  readonly property bool sleepActive: Policy.active(policy, configuration.valid, chassisLoaded, isLaptop)
  readonly property bool mediaPlaying: Policy.mediaPlaying(Mpris.players.values)

  // logind's answer per action ("yes", "challenge", "no", "na"); empty until probed.
  property var actionSupport: ({})
  readonly property var actionChoice: Policy.chooseAction(policy.suspendAction, actionSupport)
  readonly property string effectiveAction: actionChoice.action

  property bool chassisLoaded: false
  property bool isLaptop: false
  property string chassis: "unknown"
  property string lastEvent: "starting"
  property string lastEventAt: ""
  property string processError: ""
  property string stayAwakeError: ""
  // The last logind inhibitor check that failed; cleared by the next good one.
  property string inhibitorError: ""
  // The same for the app inhibitor check.
  property string appInhibitorError: ""
  // Why the last chassis check failed; empty once a check answers.
  property string chassisCheckError: ""
  // A failed chassis check keeps a laptops-only policy off: no attempt runs,
  // so an attempt's error is older. With laptopsOnly false it keeps nothing
  // off, and the last attempt's error comes first.
  readonly property string lastError: configuration.error || stayAwakeError || inhibitorError || appInhibitorError || (policy.laptopsOnly ? chassisCheckError || processError : processError || chassisCheckError)
  property bool unloading: false
  property bool stayAwakeStateKnown: false
  property bool stayAwakeObserved: false
  property bool lastStayAwake: false

  // One sleep attempt at a time: probing sleep actions, checking logind and
  // app inhibitors, locking, rechecking both, suspending.
  property string phase: "idle"
  property string attemptSource: ""
  // Incremented whenever user activity resumes, so an attempt started in an
  // earlier idle period never commits or records a failure after a wake.
  property int idleEpoch: 0
  property int attemptEpoch: 0
  // An idle request from the other power source that arrived while an
  // attempt was running; its monitor fires only once, so it is kept.
  property string pendingSource: ""
  property string deferredReason: ""
  property string lastLockResult: ""
  property string blockInhibited: ""
  // The last app inhibitor check: its state ("" before the first, see
  // Policy.readAppInhibitors, or "failed") and the apps it listed.
  property string appInhibitorState: ""
  property var appInhibitors: []
  property int failureStreak: 0
  // Failure notifications are shown once per idle period.
  property var notified: ({})
  // "Sleep isn't available" describes the machine, not one idle period:
  // shown once per configuration (see applyConfiguration).
  property bool unavailableNotified: false
  // The suspendAction whose fallback notice was shown; a new suspendAction
  // gets its own (see applyConfiguration).
  property string fallbackNotified: ""
  readonly property int retryBaseMs: 60000
  // How long systemctl may take to hand the sleep request to logind; it
  // normally returns within a second or two (see suspendWatchdog).
  readonly property int suspendWatchdogMs: 60000
  // The sleep request in flight: suspendProcess's exit, its failure to start
  // and the watchdog each settle it, and only the first one counts.
  property bool suspendPending: false
  property int suspendAttempts: 0
  property double suspendStartedAt: 0

  function nowIso() {
    return new Date().toISOString()
  }

  function logEvent(event, details) {
    var suffix = details ? ": " + String(details) : ""
    root.lastEventAt = nowIso()
    root.lastEvent = event + suffix
    console.log("foamy.idle-suspend " + root.lastEventAt + " " + root.lastEvent)
  }

  function currentSource() {
    return UPower.onBattery ? "battery" : "ac"
  }

  function monitorFor(source) {
    return source === "battery" ? batteryMonitor : acMonitor
  }

  // Everything that must still hold right before each step of an attempt.
  function stillIdle(source, epoch) {
    var monitor = monitorFor(source)
    return !root.unloading && (epoch === undefined || epoch === root.idleEpoch) && root.suspendAllowed && source === currentSource() && monitor.enabled && monitor.isIdle
  }

  function notifyOnce(key, title, body, urgency) {
    if (root.unloading || notified[key])
      return
    var next = {}
    for (const name in notified)
      next[name] = true
    next[key] = true
    notified = next
    Quickshell.execDetached(["notify-send", "-a", "Foamy Idle Suspend", "-u", urgency || "normal", "-h", "string:omarchy-glyph:\u{f04b2}", "--", title, body])
  }

  function requestSuspend(source) {
    if (!stillIdle(source)) {
      logEvent("suspend-skipped", source + " current=" + currentSource())
      return
    }
    if (root.phase !== "idle") {
      // A repeat for the same source and idle period is redundant; a request
      // for the other source or a new idle period runs once this attempt ends.
      if (source !== root.attemptSource || root.idleEpoch !== root.attemptEpoch)
        root.pendingSource = source
      logEvent("suspend-skipped", "request already running")
      return
    }
    if (deferForMedia())
      return finishAttempt("suspend-deferred", "media playing")
    root.deferredReason = ""
    root.attemptSource = source
    root.attemptEpoch = root.idleEpoch
    // Ask logind again on every attempt: swap and hibernation can change
    // between attempts, and "auto" follows them.
    root.phase = "probing"
    probeActions()
  }

  function afterActionProbe() {
    if (root.unloading)
      return
    if (!stillIdle(root.attemptSource, root.attemptEpoch))
      return finishAttempt("suspend-skipped", "activity during checks")
    if (!root.effectiveAction) {
      root.processError = "No sleep action is available on this system"
      finishAttempt("suspend-unavailable", root.policy.suspendAction)
      if (root.unavailableNotified)
        return
      root.unavailableNotified = true
      notifyOnce("unavailable", FoamyI18n.t("Sleep isn't available"), FoamyI18n.t("This computer reports that it can't suspend, so automatic sleep is off."))
      return
    }
    // Subscribe before taking the snapshot that authorizes this attempt.
    root.phase = "watching-inhibitors"
    inhibitorWatch.active = true
  }

  // Media can start (remote control, a timer) while the asynchronous checks
  // or the lock run, so every step re-checks it. The deferral is retried as
  // soon as playback stops while still idle (onMediaPlayingChanged).
  function deferForMedia() {
    if (!root.policy.pauseForMedia || !root.mediaPlaying)
      return false
    root.deferredReason = "media-playing"
    return true
  }

  // Reset before the start, like the other probes: a start that fails may
  // never report running, so exitSeen can't be reset from runningChanged.
  function checkInhibitors() {
    inhibitorProbe.exitSeen = false
    inhibitorProbe.startedAt = Date.now()
    inhibitorProbe.running = true
  }

  // `cut`: busctl's reply ran past outputLimit, so it is no answer even
  // when its start parses.
  function afterInhibitorCheck(exitCode, timedOut, text, errorText, cut) {
    if (root.unloading)
      return
    var check = timedOut ? {
      ok: false,
      value: "",
      error: "no answer within " + root.inhibitorTimeoutSec + " seconds"
    } : exitCode === 0 && cut ? {
      ok: false,
      value: "",
      error: "busctl printed more than " + root.outputLimit + " characters"
    } : Policy.readBlockInhibited(exitCode, text, errorText)
    root.blockInhibited = check.value
    root.inhibitorError = check.ok ? "" : "Couldn't check logind inhibitors: " + check.error
    if (!stillIdle(root.attemptSource, root.attemptEpoch))
      return finishAttempt("suspend-skipped", "activity during checks")
    if (deferForMedia())
      return finishAttempt("suspend-deferred", "media playing")
    // Unknown is not "none": an idle inhibitor (systemd-inhibit around a
    // backup) is only honored here, logind doesn't enforce it for suspend.
    if (!check.ok) {
      root.deferredReason = "inhibitor-check-failed"
      finishAttempt("suspend-deferred", root.inhibitorError)
      scheduleRetry()
      return
    }
    if (Policy.blockedByInhibitor(check.value)) {
      root.deferredReason = "inhibited"
      finishAttempt("suspend-deferred", "logind inhibitor: " + check.value)
      scheduleRetry()
      return
    }
    if (root.phase === "inhibitors-changed") {
      // The diagnostic read found the blocker already released. A retry
      // starts with fresh lock and inhibitor evidence.
      root.deferredReason = "inhibitors-changed"
      finishAttempt("suspend-deferred", "logind inhibitors changed during checks")
      scheduleRetry()
      return
    }
    // Apps that hold org.freedesktop.ScreenSaver are asked next, in the same
    // check before locking or after it.
    root.phase = root.phase === "rechecking" ? "rechecking-apps" : "checking-apps"
    checkAppInhibitors()
  }

  // Reset before the start, like the other probes: a start that fails never
  // reports running.
  function checkAppInhibitors() {
    appInhibitorProbe.exitSeen = false
    appInhibitorProbe.startedAt = Date.now()
    appInhibitorProbe.running = true
  }

  // `cut`: the idle status ran past appInhibitorOutputLimit, no answer.
  function afterAppInhibitorCheck(exitCode, timedOut, text, errorText, cut) {
    if (root.unloading)
      return
    var check = timedOut ? {
      ok: false,
      error: "no answer within " + root.appInhibitorTimeoutSec + " seconds"
    } : exitCode === 0 && cut ? {
      ok: false,
      error: "the idle status printed more than " + root.appInhibitorOutputLimit + " characters"
    } : Policy.readAppInhibitors(exitCode, text, errorText)
    root.appInhibitorState = check.ok ? check.state : "failed"
    root.appInhibitors = check.ok ? check.inhibitors : []
    root.appInhibitorError = check.ok ? "" : "Couldn't check app inhibitors: " + check.error
    if (!stillIdle(root.attemptSource, root.attemptEpoch))
      return finishAttempt("suspend-skipped", "activity during checks")
    if (deferForMedia())
      return finishAttempt("suspend-deferred", "media playing")
    // Like a failed logind check: no answer is not "no inhibitor".
    if (!check.ok) {
      root.deferredReason = "app-inhibitor-check-failed"
      finishAttempt("suspend-deferred", root.appInhibitorError)
      scheduleRetry()
      return
    }
    if (check.state === "inhibited") {
      root.deferredReason = "app-inhibited"
      finishAttempt("suspend-deferred", "app inhibitor: " + check.inhibitors.map(function (inhibitor) {
        return inhibitor.app || "unnamed app"
      }).join(", "))
      scheduleRetry()
      return
    }
    // The second check runs after locking, right before sleeping: an
    // inhibitor taken while the lock was coming up still keeps us awake.
    if (root.policy.lockBeforeSuspend) {
      // Inhibitor checks can outlast the lock. Only read its status on the
      // second pass, so a released lock ends this attempt.
      root.phase = root.phase === "rechecking-apps" ? "confirming-lock" : "locking"
      // Reset before the start: a start that fails never reports running.
      lockProcess.exitSeen = false
      lockProcess.running = true
    } else {
      runSuspend()
    }
  }

  function afterLock(result) {
    if (root.unloading)
      return
    if (!stillIdle(root.attemptSource, root.attemptEpoch))
      return finishAttempt("suspend-skipped", "activity while locking")
    root.lastLockResult = result
    if (result === "secure") {
      if (deferForMedia())
        return finishAttempt("suspend-deferred", "media playing")
      if (root.phase === "confirming-lock")
        return runSuspend()
      root.phase = "rechecking"
      checkInhibitors()
      return
    }
    // Defense in depth: never sleep with the session exposed. The user is
    // told, and the attempt repeats while the computer stays idle.
    root.failureStreak += 1
    root.processError = "The screen did not lock (" + result + ")"
    finishAttempt("lock-failed", result)
    notifyOnce("lock-failed", FoamyI18n.t("Screen didn't lock"), FoamyI18n.t("Automatic sleep was skipped because the screen couldn't be locked. It tries again while the computer stays idle."), "critical")
    scheduleRetry()
  }

  function runSuspend() {
    // Last synchronous check before the sleep command.
    if (!stillIdle(root.attemptSource, root.attemptEpoch))
      return finishAttempt("suspend-skipped", "activity before sleep")
    if (deferForMedia())
      return finishAttempt("suspend-deferred", "media playing")
    // Keep the idle countdown armed during a read, but wait for any queued
    // successor before committing sleep with the last known value.
    if (stayAwakeProbe.running || root.stateRefreshPending) {
      inhibitorWatch.active = false
      root.phase = "waiting-stay-awake"
      return
    }
    if (!inhibitorWatch.monitor || !inhibitorWatch.monitor.healthy)
      return root.afterInhibitorCheck(-1, false, "", "lost the logind inhibitor watch")
    if (inhibitorWatch.monitor.invalidated) {
      // Never commit this attempt. Read once to report the current blocker.
      inhibitorWatch.active = false
      root.phase = "inhibitors-changed"
      checkInhibitors()
      return
    }
    inhibitorWatch.active = false
    root.phase = "suspending"
    root.processError = ""
    // No polkit prompt: logind can answer "challenge" (a sleep inhibitor
    // taken just now, site rules), and a password dialog behind the lock
    // would wait for nobody until the watchdog. Without it the request fails
    // at once and is reported and retried like any other failure.
    suspendProcess.command = ["systemctl", "--no-ask-password", root.effectiveAction]
    logEvent("suspend-request", root.attemptSource + " " + root.effectiveAction)
    root.suspendAttempts += 1
    suspendProcess.attempt = root.suspendAttempts
    root.suspendPending = true
    root.suspendStartedAt = Date.now()
    suspendWatchdog.restart()
    suspendProcess.running = true
  }

  // The one way a sleep request ends; later calls for the same attempt
  // (runningChanged after exited, the exit of a request the watchdog
  // stopped) find nothing pending.
  function settleSuspend(attempt, exitCode, errorText) {
    if (root.unloading || !root.suspendPending || attempt !== root.suspendAttempts)
      return
    root.suspendPending = false
    suspendWatchdog.stop()
    afterSuspend(exitCode, errorText)
  }

  function afterSuspend(exitCode, errorText) {
    if (root.unloading)
      return
    if (!stillIdle(root.attemptSource, root.attemptEpoch)) {
      if (exitCode === 0) {
        root.failureStreak = 0
        return finishAttempt("resume", "suspend request completed")
      }
      return finishAttempt("suspend-skipped", "activity during sleep")
    }
    if (exitCode !== 0) {
      root.failureStreak += 1
      root.processError = Policy.errorLine(errorText) || "systemctl " + root.effectiveAction + " failed"
      const summary = root.processError.replace(/[.\s]+$/, "") || "systemctl " + root.effectiveAction + " failed"
      finishAttempt("suspend-error", root.processError)
      notifyOnce("suspend-failed", FoamyI18n.t("Automatic sleep failed"), FoamyI18n.t("%1. It tries again while the computer stays idle.", Policy.escapeMarkup(summary)))
      // The action may have stopped being available (swap removed, …).
      probeActions()
    } else {
      root.failureStreak = 0
      finishAttempt("resume", "suspend request completed")
    }
    // A wake without input (RTC, USB, lid) can leave the compositor idle:
    // ask again later instead of waiting for activity that never comes.
    scheduleRetry()
  }

  function finishAttempt(event, details) {
    inhibitorWatch.active = false
    root.phase = "idle"
    logEvent(event, details)
    var pending = root.pendingSource
    root.pendingSource = ""
    if (pending && pending === currentSource())
      Qt.callLater(resumeIfIdle)
  }

  // Start an attempt for the current power source if it is idle and nothing
  // is running; requestSuspend re-checks everything else.
  function resumeIfIdle() {
    if (root.unloading)
      return
    var source = currentSource()
    if (root.phase === "idle" && monitorFor(source).isIdle)
      requestSuspend(source)
  }

  function scheduleRetry() {
    retryTimer.interval = Policy.retryDelayMs(root.failureStreak, root.retryBaseMs)
    retryTimer.restart()
  }

  function activityResumed() {
    if (batteryMonitor.isIdle || acMonitor.isIdle)
      return
    root.idleEpoch += 1
    retryTimer.stop()
    root.failureStreak = 0
    root.deferredReason = ""
    root.notified = ({})
  }

  function probeActions() {
    if (root.unloading || actionProbe.running)
      return
    // Reset before the start: a start that fails never reports running.
    actionProbe.exitSeen = false
    actionProbe.running = true
  }

  // The probe's one way to end: its exit, or a start that failed.
  function afterActionProbeRun(text) {
    if (root.unloading)
      return
    root.applyActionProbe(text)
    if (root.phase === "probing")
      root.afterActionProbe()
  }

  function applyActionProbe(text) {
    root.actionSupport = Policy.parseActionSupport(text)
    logEvent("actions", JSON.stringify(root.actionSupport))
  }

  function maybeNotifyActionFallback() {
    if (root.unloading || !root.actionChoice.fallback || !root.sleepActive || root.fallbackNotified === root.policy.suspendAction)
      return
    root.fallbackNotified = root.policy.suspendAction
    root.logEvent("action-fallback", root.policy.suspendAction + " unavailable, using suspend")
    Quickshell.execDetached(["notify-send", "-a", "Foamy Idle Suspend", "-u", "normal", "-h", "string:omarchy-glyph:\u{f04b2}", "--", FoamyI18n.t("%1 isn't available", root.policy.suspendAction), FoamyI18n.t("Automatic sleep uses suspend instead. Set up hibernation, or set suspendAction to auto.")])
  }

  onActionChoiceChanged: maybeNotifyActionFallback()
  onSleepActiveChanged: maybeNotifyActionFallback()

  onMediaPlayingChanged: {
    if (root.unloading || mediaPlaying || deferredReason !== "media-playing" || phase !== "idle")
      return
    deferredReason = ""
    var source = currentSource()
    if (monitorFor(source).isIdle)
      requestSuspend(source)
  }

  function syncStayAwakeNotification(stayAwake) {
    // Establish the startup baseline without presenting persisted state as a
    // fresh user action after every shell restart.
    if (!root.stayAwakeObserved) {
      root.lastStayAwake = stayAwake
      root.stayAwakeObserved = true
      return
    }
    if (root.lastStayAwake === stayAwake)
      return
    root.lastStayAwake = stayAwake
    // Only where this plugin would put the computer to sleep.
    if (!root.sleepActive || root.unloading)
      return
    Quickshell.execDetached(["notify-send", "-a", "omarchy-action", "-u", "low", "-h", "boolean:transient:true", "-h", "string:omarchy-glyph:" + (stayAwake ? "\u{f0176}" : "\u{f0faa}"), "--", stayAwake ? FoamyI18n.t("Stay awake enabled") : FoamyI18n.t("Stay awake disabled"), stayAwake ? FoamyI18n.t("Automatic sleep is paused") : FoamyI18n.t("Automatic sleep is back on")])
  }

  function statusJson() {
    return JSON.stringify({
      enabled: batteryMonitor.enabled || acMonitor.enabled,
      configPath: root.configPath,
      configValid: root.configuration.valid,
      // Entry keys that aren't settings (a typo keeps that setting's default).
      unknownKeys: root.configuration.unknownKeys || [],
      policy: root.policy,
      effectiveAction: root.effectiveAction,
      // What "auto" resolved to at the last probe (null for explicit actions).
      autoAction: root.policy.suspendAction === "auto" ? root.effectiveAction : null,
      actionFallback: root.actionChoice.fallback,
      actionSupport: root.actionSupport,
      chassis: root.chassis,
      chassisLoaded: root.chassisLoaded,
      isLaptop: root.isLaptop,
      onBattery: UPower.onBattery,
      stayAwake: root.stayAwakeStateKnown ? root.lastStayAwake : null,
      batteryTimeout: root.batteryTimeoutSeconds,
      mediaPlaying: root.mediaPlaying,
      monitors: {
        batteryEnabled: batteryMonitor.enabled,
        batteryIdle: batteryMonitor.isIdle,
        acEnabled: acMonitor.enabled,
        acIdle: acMonitor.isIdle
      },
      phase: root.phase,
      suspendRunning: suspendProcess.running,
      deferredReason: root.deferredReason,
      blockInhibited: root.blockInhibited,
      appInhibitorState: root.appInhibitorState,
      appInhibitors: root.appInhibitors,
      lastLockResult: root.lastLockResult,
      failureStreak: root.failureStreak,
      retryScheduled: retryTimer.running,
      retryInMs: retryTimer.running ? retryTimer.interval : null,
      lastEvent: root.lastEvent,
      lastEventAt: root.lastEventAt,
      lastError: root.lastError
    })
  }

  IdleMonitor {
    id: batteryMonitor
    enabled: root.suspendAllowed && UPower.onBattery && root.batteryTimeoutSeconds !== null
    timeout: root.batteryTimeoutSeconds === null ? 1 : root.batteryTimeoutSeconds
    respectInhibitors: true
    onIsIdleChanged: isIdle ? root.requestSuspend("battery") : root.activityResumed()
  }

  IdleMonitor {
    id: acMonitor
    enabled: root.suspendAllowed && !UPower.onBattery && root.acTimeoutSeconds !== null
    timeout: root.acTimeoutSeconds === null ? 1 : root.acTimeoutSeconds
    respectInhibitors: true
    onIsIdleChanged: isIdle ? root.requestSuspend("ac") : root.activityResumed()
  }

  // Retries while the computer stays idle: after a failed or deferred
  // attempt, and after a wake that brought no input.
  Timer {
    id: retryTimer
    repeat: false
    onTriggered: {
      if (root.unloading)
        return
      var source = root.currentSource()
      if (root.monitorFor(source).isIdle)
        root.requestSuspend(source)
    }
  }

  function applyConfiguration(next) {
    // Keep the current object when nothing effective changed, so the idle
    // monitors keep counting through unrelated shell.json writes.
    if (Policy.sameConfiguration(root.configuration, next))
      return
    var actionChanged = next.settings.suspendAction !== root.policy.suspendAction
    // Before the new configuration applies: applying it can show the new
    // setting's fallback notice at once.
    if (actionChanged)
      root.fallbackNotified = ""
    root.configuration = next
    root.unavailableNotified = false
    root.logEvent(next.valid ? "config-ready" : "config-error", next.error)
    if (next.unknownKeys && next.unknownKeys.length)
      root.logEvent("config-unknown-keys", next.unknownKeys.join(", "))
    if (actionChanged)
      probeActions()
    // A deferred attempt has no idle transition left to wake it; re-evaluate
    // it under the new settings (for example pauseForMedia turned off).
    if (root.deferredReason !== "")
      Qt.callLater(resumeIfIdle)
  }

  // A tool that rewrites shell.json in place (truncate, then write, as with
  // `jq … > shell.json`) can be read half-done; the shell itself writes
  // atomically. Text that isn't JSON at all keeps the configuration in force
  // and is read once more after configRereadMs; only an unreadable re-read
  // applies the error. A complete but invalid entry applies at once.
  readonly property int configRereadMs: 250
  property bool configReread: false

  function configLoaded(text) {
    var next = Policy.parseConfig(text)
    if (!next.valid && !Policy.parsesAsJson(text) && !root.configReread) {
      if (!configRereadTimer.running) {
        root.logEvent("config-partial", "reading shell.json again in " + root.configRereadMs + " ms")
        configRereadTimer.restart()
      }
      return
    }
    configRereadTimer.stop()
    root.configReread = false
    root.applyConfiguration(next)
  }

  Timer {
    id: configRereadTimer
    interval: root.configRereadMs
    repeat: false
    onTriggered: {
      if (root.unloading)
        return
      root.configReread = true
      root.readConfiguration()
    }
  }

  // The scoped service API can write this plugin's plugins[] entry
  // (shell.updateEntryInline) but offers no way to read it. Watch the same
  // file as the stock shell so edits apply without private host access.
  FileView {
    id: configFile
    path: root.configPath
    watchChanges: true
    printErrors: false
    preload: false
    onFileChanged: root.readConfiguration()
  }

  // head bounds the pipe itself. Keep one extra byte to distinguish a file
  // exactly at the limit from an oversized file with a valid JSON prefix.
  readonly property int configByteLimit: 1048576
  property bool configReadPending: false

  function readConfiguration() {
    if (root.unloading)
      return
    if (configReader.running) {
      root.configReadPending = true
      return
    }
    root.configReadPending = false
    configReader.exitSeen = false
    configReader.running = true
  }

  function configurationRead(ok) {
    if (root.unloading)
      return
    // A write during this read supersedes both its result and its errors.
    if (root.configReadPending)
      return root.readConfiguration()
    if (ok && configOutput.data.byteLength <= root.configByteLimit)
      return root.configLoaded(configOutput.text)
    configRereadTimer.stop()
    root.configReread = false
    root.applyConfiguration({
      valid: false,
      settings: Policy.defaults(),
      error: ok ? "shell.json exceeds " + root.configByteLimit + " bytes" : "Cannot read " + root.configPath,
      unknownKeys: []
    })
  }

  Process {
    id: configReader
    property bool exitSeen: false
    command: ["timeout", "--kill-after=1s", "3s", "head", "-c", String(root.configByteLimit + 1), "--", root.configPath]
    stdout: StdioCollector {
      id: configOutput
      waitForEnd: true
    }
    onExited: function (exitCode, exitStatus) {
      exitSeen = true
      root.configurationRead(exitStatus === 0 && exitCode === 0)
    }
    onRunningChanged: if (!running && !exitSeen) {
      exitSeen = true
      root.configurationRead(false)
    }
  }

  // Use Omarchy's persisted state rather than a restricted cross-plugin API.
  function refreshStayAwakeState() {
    if (root.unloading)
      return
    if (stayAwakeProbe.running) {
      root.stateRefreshPending = true
      return
    }
    root.stateRefreshPending = false
    // Keep the last known Stay awake state in force while re-probing, just as
    // configFile keeps the last configuration: resetting stayAwakeStateKnown
    // on unrelated indicator writes would briefly disarm and restart the
    // compositor idle countdown. At startup it begins false, and any failed
    // read clears it in stayAwakeFailed.
    stayAwakeProbe.exitSeen = false
    stayAwakeProbe.startedAt = Date.now()
    stayAwakeProbe.running = true
  }

  // A Stay awake read that failed: sleep stays off until a read succeeds.
  function stayAwakeFailed(message) {
    root.stayAwakeStateKnown = false
    root.stayAwakeError = message
    root.logEvent("idle-state-error", root.stayAwakeError)
  }

  function afterStayAwakeRead() {
    stayAwakeWatcher.reload()
    if (root.stateRefreshPending) {
      root.refreshStayAwakeState()
    } else if (root.phase === "waiting-stay-awake") {
      if (!stillIdle(root.attemptSource, root.attemptEpoch))
        return finishAttempt("suspend-skipped", "idle policy changed during Stay awake check")
      // The wait can outlast a lock or inhibitor change. Repeat the checks.
      root.phase = "probing"
      probeActions()
    }
  }

  FileView {
    id: stayAwakeParentWatcher
    path: root.stayAwakeParentDir
    watchChanges: true
    printErrors: false
    onFileChanged: {
      stayAwakeWatcher.reload()
      root.refreshStayAwakeState()
    }
  }

  FileView {
    id: stayAwakeWatcher
    path: root.stayAwakeStateDir
    watchChanges: true
    printErrors: false
    onFileChanged: root.refreshStayAwakeState()
    // Ensure the indicators directory exists so QFileSystemWatcher can watch
    // it before the first Stay awake toggle creates indicators/stay-awake.
    onLoadFailed: function (error) {
      if (!root.unloading && error === FileViewError.FileNotFound && !stayAwakeDirEnsure.running)
        stayAwakeDirEnsure.running = true
    }
  }

  Process {
    id: stayAwakeDirEnsure
    command: ["mkdir", "-p", "--", root.stayAwakeStateDir]
    onExited: function (exitCode) {
      if (root.unloading || exitCode !== 0)
        return
      stayAwakeParentWatcher.reload()
      stayAwakeWatcher.reload()
      root.refreshStayAwakeState()
    }
  }

  Process {
    id: stayAwakeProbe
    property bool exitSeen: false
    property double startedAt: 0
    command: ["timeout", "--kill-after=1s", root.stayAwakeTimeoutSec + "s", "omarchy", "toggle", "idle", "status"]
    stdout: FoamyBoundedCollector {
      id: awakeOutput
      limit: root.outputLimit
    }
    onStarted: awakeOutput.clear()
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      stayAwakeProbe.exitSeen = true
      // 126/127 are timeout's own codes: omarchy couldn't run.
      if (Policy.stoppedAtDeadline(exitCode, exitStatus !== 0, Date.now() - stayAwakeProbe.startedAt, root.stayAwakeTimeoutSec * 1000)) {
        root.stayAwakeFailed("omarchy toggle idle status didn't finish within " + root.stayAwakeTimeoutSec + " seconds")
      } else if (exitCode === 126 || exitCode === 127) {
        root.stayAwakeFailed("omarchy toggle idle status couldn't start")
      } else {
        try {
          if (exitCode !== 0)
            throw new Error("idle status exited " + exitCode)
          if (awakeOutput.truncated)
            throw new Error("idle status printed more than " + root.outputLimit + " characters")
          const state = JSON.parse(awakeOutput.text)
          if (typeof state.enabled !== "boolean")
            throw new Error("idle status missing enabled")
          root.syncStayAwakeNotification(state.enabled)
          root.stayAwakeError = ""
          root.stayAwakeStateKnown = true
        } catch (error) {
          root.stayAwakeFailed(String(error))
        }
      }
      root.afterStayAwakeRead()
    }
    // Not running without an exit: `timeout` couldn't start (no exited()).
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.stayAwakeFailed("omarchy toggle idle status couldn't start")
      root.afterStayAwakeRead()
    }
  }

  // Reset before the start: a start that fails never reports running.
  function checkChassis() {
    if (root.unloading)
      return
    chassisProbe.exitSeen = false
    chassisProbe.startedAt = Date.now()
    chassisProbe.running = true
  }

  // `cut`: the reply ran past outputLimit, so it is no answer and never
  // read as the chassis.
  function chassisRead(exitCode, timedOut, text, errorText, cut) {
    if (root.unloading)
      return
    root.chassis = cut ? "unknown" : String(text || "").trim() || "unknown"
    root.isLaptop = exitCode === 0 && root.chassis === "laptop"
    root.chassisLoaded = true
    if (exitCode !== 0 || cut) {
      // 126/127 are timeout's own codes: hostnamectl couldn't run.
      if (timedOut)
        root.chassisCheckError = "hostnamectl chassis didn't finish within " + root.chassisTimeoutSec + " seconds"
      else if (exitCode === 126 || exitCode === 127)
        root.chassisCheckError = "hostnamectl chassis couldn't start"
      else if (exitCode !== 0)
        root.chassisCheckError = Policy.errorLine(errorText) || "hostnamectl chassis failed"
      else
        root.chassisCheckError = "hostnamectl chassis printed more than " + root.outputLimit + " characters"
      root.logEvent("chassis-error", root.chassisCheckError)
      if (root.chassisRetries < root.chassisRetryDelaysMs.length) {
        root.chassisRetryTimer.interval = root.chassisRetryDelaysMs[root.chassisRetries]
        root.chassisRetries += 1
        root.chassisRetryTimer.restart()
      }
    } else {
      root.chassisCheckError = ""
      root.logEvent("chassis-ready", root.chassis)
    }
  }

  Process {
    id: chassisProbe
    property bool exitSeen: false
    property double startedAt: 0
    command: ["timeout", "--kill-after=1s", root.chassisTimeoutSec + "s", "hostnamectl", "chassis"]
    stdout: FoamyBoundedCollector {
      id: chassisOutput
      limit: root.outputLimit
    }
    stderr: FoamyBoundedCollector {
      id: chassisError
      limit: root.outputLimit
    }
    onStarted: {
      chassisOutput.clear()
      chassisError.clear()
    }
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      chassisProbe.exitSeen = true
      root.chassisRead(exitCode, Policy.stoppedAtDeadline(exitCode, exitStatus !== 0, Date.now() - chassisProbe.startedAt, root.chassisTimeoutSec * 1000), chassisOutput.text, chassisError.text, chassisOutput.truncated)
    }
    // Not running without an exit: `timeout` couldn't start. Not a laptop
    // as far as we know, like a failed hostnamectl.
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.chassisRead(-1, false, "", "hostnamectl chassis couldn't start")
    }
  }

  // A property, so the runtime test can see when the next check is due and
  // run it at once instead of waiting minutes.
  property Timer chassisRetryTimer: Timer {
    repeat: false
    onTriggered: if (!root.unloading)
      root.checkChassis()
  }

  // Which sleep actions logind can run. Hibernation needs setup that stock
  // Omarchy only does on request, so suspend-then-hibernate is often "na".
  Process {
    id: actionProbe
    property bool exitSeen: false
    command: ["timeout", "--kill-after=1s", "5s", "bash", "-c", 'for m in CanSuspend CanHibernate CanHybridSleep CanSuspendThenHibernate; do printf "%s " "$m"; busctl --system --json=short call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager "$m" 2>/dev/null || echo "{}"; done']
    stdout: FoamyBoundedCollector {
      id: actionOutput
      limit: root.outputLimit
    }
    onStarted: actionOutput.clear()
    onExited: {
      if (root.unloading)
        return
      actionProbe.exitSeen = true
      // A reply cut at outputLimit is no answer for any action, like a
      // probe that couldn't start.
      if (actionOutput.truncated)
        root.logEvent("actions-error", "the action probe printed more than " + root.outputLimit + " characters")
      root.afterActionProbeRun(actionOutput.truncated ? "" : actionOutput.text)
    }
    // Not running without an exit: the probe couldn't start (no exited()).
    // No answer for any action, like a failed busctl call inside the probe:
    // the attempt goes on and systemctl decides, instead of waiting at
    // "probing" for good.
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.logEvent("actions-error", "the action probe couldn't start")
      root.afterActionProbeRun("")
    }
  }

  // One subscription per attempt. dbus-monitor dispatches NameAcquired
  // after it has installed its matches, including on an unprivileged bus.
  // Once subscribed, each remaining probe already has its own deadline.
  Loader {
    id: inhibitorWatch
    active: false
    readonly property InhibitorMonitor monitor: item as InhibitorMonitor
    onLoaded: monitor.running = true
    sourceComponent: InhibitorMonitor {}
  }

  Timer {
    interval: root.inhibitorTimeoutSec * 1000
    running: root.phase === "watching-inhibitors"
    onTriggered: if (!root.unloading)
      root.afterInhibitorCheck(-1, false, "", "timed out subscribing to logind inhibitor changes")
  }

  component InhibitorMonitor: Process {
    id: watch
    readonly property bool subscribed: /^signal [^\n]*sender=org\.freedesktop\.DBus [^\n]*interface=org\.freedesktop\.DBus; member=NameAcquired\n/m.test(watchOutput.text)
    readonly property bool healthy: running && subscribed && !watchOutput.truncated
    // A changed value and an invalidated property both name the key.
    // A new owner also invalidates snapshots from the old logind.
    readonly property bool invalidated: /^ +string "BlockInhibited"\n/m.test(watchOutput.text) || /; member=NameOwnerChanged\n/.test(watchOutput.text)
    command: ["setpriv", "--pdeathsig", "TERM", "dbus-monitor", "--system", "type='signal',sender='org.freedesktop.login1',path='/org/freedesktop/login1',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',arg0='org.freedesktop.login1.Manager'", "type='signal',sender='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.freedesktop.login1'"]
    stdout: FoamyBoundedCollector {
      id: watchOutput
      // A complete attempt keeps at most 64 Ki UTF-16 units of signal text.
      limit: 65536
    }
    onHealthyChanged: {
      if (root.unloading || !inhibitorWatch.active || inhibitorWatch.item !== watch || root.phase !== "watching-inhibitors" || !healthy)
        return
      root.phase = "checking"
      root.checkInhibitors()
    }
    onRunningChanged: {
      if (!running && !root.unloading && inhibitorWatch.active && inhibitorWatch.item === watch && root.phase === "watching-inhibitors")
        root.afterInhibitorCheck(-1, false, "", "couldn't subscribe to logind inhibitor changes")
    }
    Component.onDestruction: running = false
  }

  // Applications that hold a logind "idle" or "sleep" block inhibitor
  // (systemd-inhibit, GNOME/KDE apps) keep the computer awake.
  Process {
    id: inhibitorProbe
    property bool exitSeen: false
    property double startedAt: 0
    command: ["timeout", "--kill-after=1s", root.inhibitorTimeoutSec + "s", "busctl", "--system", "--json=short", "get-property", "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "BlockInhibited"]
    stdout: FoamyBoundedCollector {
      id: inhibitorOutput
      limit: root.outputLimit
    }
    stderr: FoamyBoundedCollector {
      id: inhibitorErrorOutput
      limit: root.outputLimit
    }
    onStarted: {
      inhibitorOutput.clear()
      inhibitorErrorOutput.clear()
    }
    // Not running without an exit: the check couldn't start (no exited()).
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.afterInhibitorCheck(-1, false, "", "busctl couldn't start")
    }
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      inhibitorProbe.exitSeen = true
      root.afterInhibitorCheck(exitCode, Policy.stoppedAtDeadline(exitCode, exitStatus !== 0, Date.now() - inhibitorProbe.startedAt, root.inhibitorTimeoutSec * 1000), inhibitorOutput.text, inhibitorErrorOutput.text, inhibitorOutput.truncated)
    }
  }

  // Apps holding an org.freedesktop.ScreenSaver inhibit (a browser playing
  // video, a presentation), as the stock idle service lists them. They turn
  // its screensaver and lock off but not this plugin's idle monitors.
  Process {
    id: appInhibitorProbe
    property bool exitSeen: false
    property double startedAt: 0
    command: ["timeout", "--kill-after=1s", root.appInhibitorTimeoutSec + "s", "omarchy-shell", "idle", "status"]
    stdout: FoamyBoundedCollector {
      id: appInhibitorOutput
      limit: root.appInhibitorOutputLimit
    }
    stderr: FoamyBoundedCollector {
      id: appInhibitorErrorOutput
      limit: root.outputLimit
    }
    onStarted: {
      appInhibitorOutput.clear()
      appInhibitorErrorOutput.clear()
    }
    // Not running without an exit: the check couldn't start (no exited()).
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.afterAppInhibitorCheck(-1, false, "", "omarchy-shell couldn't start")
    }
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      appInhibitorProbe.exitSeen = true
      root.afterAppInhibitorCheck(exitCode, Policy.stoppedAtDeadline(exitCode, exitStatus !== 0, Date.now() - appInhibitorProbe.startedAt, root.appInhibitorTimeoutSec * 1000), appInhibitorOutput.text, appInhibitorErrorOutput.text, appInhibitorOutput.truncated)
    }
  }

  // Lock through the public lock interface (foamy.lock or the stock lock) and
  // wait for ext-session-lock to report the session secure, like Omarchy's
  // pre-suspend omarchy-system-sleep-lock does. The last check only reads
  // status. Both passes accept one complete status object within 1 MiB.
  Process {
    id: lockProcess
    property bool exitSeen: false
    command: ["timeout", "--kill-after=1s", "12s", "bash", "-c", `set -o pipefail
      request() {
        case $(timeout --kill-after=0.2s 2s omarchy-shell lock lock 2>/dev/null) in
          missing-pam) echo missing-pam; exit 3 ;;
        esac
      }
      read_state() {
        local limit=1048576
        state=$(timeout --kill-after=0.2s 1s omarchy-shell lock status 2>/dev/null |
          head -c "$((limit + 1))" |
          jq -Rser --argjson limit "$limit" 'select(utf8bytelength <= $limit) | fromjson |
            if .secure == true then "secure" elif .requested == true then "locking" else "idle" end' 2>/dev/null)
      }
      if [[ $1 == confirming-lock ]]; then
        if read_state && [[ $state == secure ]]; then echo secure; exit 0; fi
        echo not-secure; exit 1
      fi
      request
      for _ in {1..40}; do
        if read_state; then
          case $state in
            secure) echo secure; exit 0 ;;
            locking) sleep 0.2; continue ;;
          esac
        fi
        request
        sleep 0.2
      done
      echo timeout; exit 4`, "lock", root.phase]
    stdout: FoamyBoundedCollector {
      id: lockOutput
      limit: root.outputLimit
    }
    onStarted: lockOutput.clear()
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      lockProcess.exitSeen = true
      var result = "probe-failed"
      if (lockOutput.truncated)
        result = "output-too-long"
      else if (exitStatus === 0 && exitCode === 0 && lockOutput.text === "secure\n")
        result = "secure"
      else if (exitStatus === 0 && exitCode === 3 && lockOutput.text === "missing-pam\n")
        result = "missing-pam"
      else if (exitStatus === 0 && exitCode === 1 && lockOutput.text === "not-secure\n")
        result = "not-secure"
      else if (exitStatus === 0 && (exitCode === 124 || exitCode === 4))
        result = "timeout"
      root.afterLock(result)
    }
    // Not running without an exit: the lock couldn't start (no exited()).
    // That is no secure lock, so no sleep, instead of waiting at "locking".
    onRunningChanged: {
      if (root.unloading || running || exitSeen)
        return
      exitSeen = true
      root.afterLock("start-failed")
    }
  }

  Process {
    id: suspendProcess
    property int attempt: 0
    stderr: FoamyBoundedCollector {
      id: suspendError
      limit: root.outputLimit
    }
    onStarted: suspendError.clear()
    onExited: function (exitCode, exitStatus) {
      if (root.unloading)
        return
      root.settleSuspend(suspendProcess.attempt, exitCode, suspendError.text)
    }
    // After exited() this finds nothing pending. Without exited() before it
    // (systemctl missing or not executable) the request never started.
    onRunningChanged: if (!root.unloading && !running)
      root.settleSuspend(suspendProcess.attempt, -1, "systemctl " + root.effectiveAction + " couldn't start")
  }

  // A sleep request that never ends would leave phase "suspending" and
  // automatic sleep off for good. Not GNU timeout: its clock counts time
  // asleep, so it would fire right after a resume. Qt timers run on
  // CLOCK_MONOTONIC, which stops while the computer sleeps, so this counts
  // only time awake with systemctl still running (systemctl returns as soon
  // as logind takes the request, or right after a resume if it is frozen
  // mid-call). If the wall clock shows the computer slept meanwhile anyway,
  // the request took effect: that counts as a completed sleep, not a failure.
  Timer {
    id: suspendWatchdog
    interval: root.suspendWatchdogMs
    repeat: false
    onTriggered: {
      if (root.unloading || !root.suspendPending)
        return
      var attempt = root.suspendAttempts
      // systemctl is the direct child: SIGKILL ends it (its exit is ignored).
      if (suspendProcess.running)
        suspendProcess.signal(9)
      if (Policy.sleptDuring(Date.now() - root.suspendStartedAt, root.suspendWatchdogMs)) {
        root.logEvent("suspend-watchdog", "systemctl " + root.effectiveAction + " was still running after a sleep")
        root.settleSuspend(attempt, 0, "")
      } else {
        root.settleSuspend(attempt, -1, "systemctl " + root.effectiveAction + " didn't finish within " + Math.round(root.suspendWatchdogMs / 1000) + " seconds")
      }
    }
  }

  Component.onCompleted: {
    logEvent("service-ready")
    readConfiguration()
    checkChassis()
    probeActions()
    refreshStayAwakeState()
  }

  Component.onDestruction: {
    root.unloading = true
    inhibitorWatch.active = false
    retryTimer.stop()
    configRereadTimer.stop()
    chassisRetryTimer.stop()
    suspendWatchdog.stop()
    configFile.watchChanges = false
    stayAwakeParentWatcher.watchChanges = false
    stayAwakeWatcher.watchChanges = false
    for (const proc of [configReader, stayAwakeDirEnsure, stayAwakeProbe, chassisProbe, actionProbe, inhibitorProbe, appInhibitorProbe, lockProcess, suspendProcess]) {
      if (proc.running)
        proc.running = false
    }
  }

  FoamyIpc {
    target: "foamy.idle-suspend"
    enabled: !root.unloading

    function status(): string {
      return root.statusJson()
    }

    function debug(): string {
      return root.statusJson()
    }
  }
}
