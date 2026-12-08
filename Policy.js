function defaults() {
  return {
    batteryTimeoutSec: 900,
    acTimeoutSec: null,
    laptopsOnly: true,
    // suspend-then-hibernate where hibernation is set up, else suspend
    // (Omarchy sets hibernation up only on request). See chooseAction.
    suspendAction: "auto",
    // Defer while an MPRIS player is playing (see mediaPlaying).
    pauseForMedia: true,
    // Lock the screen and wait for a secure lock before sleeping.
    lockBeforeSuspend: true
  }
}

var ACTIONS = ["suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate"]
// What suspendAction may be set to: "auto" or one of ACTIONS.
var CHOICES = ["auto"].concat(ACTIONS)
// logind's Manager method that says whether an action can run.
var CAN_METHODS = {
  "suspend": "CanSuspend",
  "hibernate": "CanHibernate",
  "hybrid-sleep": "CanHybridSleep",
  "suspend-then-hibernate": "CanSuspendThenHibernate"
}

// Keys on this plugin's entry that are neither a setting nor "id", sorted.
// They are reported, not rejected: a typo (batterytimeoutSec) leaves the
// setting at its default, which would otherwise go unnoticed.
function unknownKeys(entry) {
  var known = defaults()
  var names = []
  for (var key of Object.keys(entry).sort()) {
    if (key === "id" || Object.prototype.hasOwnProperty.call(known, key)) continue
    if (names.length === 8) {
      names.push("…")
      break
    }
    names.push(errorLine(key))
  }
  return names
}

function parseConfig(text) {
  var unknown = []
  try {
    var config = JSON.parse(text)
    if (!config || config.version !== 1 || !Array.isArray(config.plugins))
      throw new Error("Expected version: 1 and a plugins array in shell.json")
    var entries = config.plugins.filter(function(entry) {
      return entry && entry.id === "foamy.idle-suspend"
    })
    if (entries.length !== 1)
      throw new Error("Keep exactly one foamy.idle-suspend entry in plugins")
    var entry = entries[0]
    unknown = unknownKeys(entry)
    var policy = defaults()
    for (var key in policy) {
      if (entry[key] !== undefined) policy[key] = entry[key]
    }
    for (var name of ["batteryTimeoutSec", "acTimeoutSec"]) {
      var value = policy[name]
      if (value === null) continue
      // Keep seconds-to-milliseconds conversion within a signed 32-bit value.
      if (!Number.isInteger(value)
          || value <= 0 || value > 2147483)
        throw new Error(name + " must be null or an integer from 1 to 2147483; null disables sleep")
    }
    if (typeof policy.laptopsOnly !== "boolean")
      throw new Error("laptopsOnly must be true or false")
    if (typeof policy.pauseForMedia !== "boolean")
      throw new Error("pauseForMedia must be true or false")
    if (typeof policy.lockBeforeSuspend !== "boolean")
      throw new Error("lockBeforeSuspend must be true or false")
    if (CHOICES.indexOf(policy.suspendAction) === -1)
      throw new Error("suspendAction must be auto, suspend, hibernate, hybrid-sleep, or suspend-then-hibernate")
    return { valid: true, settings: policy, error: "", unknownKeys: unknown }
  } catch (error) {
    // Never apply a fallback sleep policy after a malformed user override.
    return { valid: false, settings: defaults(), error: String(error.message || error), unknownKeys: unknown }
  }
}

// Whether text is JSON at all. shell.json text that isn't may be a write
// still in progress (truncated, then rewritten in place), see Service.qml.
function parsesAsJson(text) {
  try { JSON.parse(text); return true } catch (error) { return false }
}

// Same effective configuration: a write to shell.json that changes nothing
// here (bar edits, other plugins) must not restart the idle countdown.
function sameConfiguration(a, b) {
  if (!a || !b) return false
  return a.valid === b.valid && a.error === b.error && JSON.stringify(a.settings) === JSON.stringify(b.settings)
    && JSON.stringify(a.unknownKeys || []) === JSON.stringify(b.unknownKeys || [])
}

function allowed(policy, configValid, chassisLoaded, isLaptop, idleEnabled) {
  return configValid && idleEnabled && (!policy.laptopsOnly || (chassisLoaded && isLaptop))
}

// Whether this plugin would sleep at all, Stay awake aside. Its notifications
// stay quiet on machines where it does nothing.
function active(policy, configValid, chassisLoaded, isLaptop) {
  return allowed(policy, configValid, chassisLoaded, isLaptop, true)
    && (policy.batteryTimeoutSec !== null || policy.acTimeoutSec !== null)
}

// Shared with foamy-lock (Model.mediaPlaying), see tests/media-playing.json:
// media is playing when any MPRIS player reports isPlaying === true.
function mediaPlaying(players) {
  var list = players || []
  for (var i = 0; i < list.length; i++) {
    if (list[i] && list[i].isPlaying === true) return true
  }
  return false
}

// logind's BlockInhibited is a colon-separated list ("idle:sleep").
function blockedByInhibitor(blockInhibited) {
  var what = String(blockInhibited || "").split(":")
  return what.indexOf("idle") !== -1 || what.indexOf("sleep") !== -1
}

// The action probe's output: one "<CanMethod> <busctl --json=short reply>"
// line per method, "{}" when the call failed. Returns the answer per action
// (see usable); lines that don't parse or name another method are skipped,
// so a failed call leaves its action unknown.
function parseActionSupport(text) {
  var answers = {}
  var lines = String(text || "").split("\n")
  for (var i = 0; i < lines.length; i++) {
    var space = lines[i].indexOf(" ")
    if (space < 0) continue
    var method = lines[i].slice(0, space)
    var reply
    try { reply = JSON.parse(lines[i].slice(space + 1)) } catch (error) { continue }
    if (!reply || reply.type !== "s" || !Array.isArray(reply.data) || reply.data.length !== 1) continue
    var answer = reply.data[0]
    if (["yes", "no", "challenge", "na"].indexOf(answer) === -1) continue
    for (var a = 0; a < ACTIONS.length; a++) {
      if (CAN_METHODS[ACTIONS[a]] === method) answers[ACTIONS[a]] = answer
    }
  }
  return answers
}

// A command's error output as status (lastError) and notifications show it:
// the first line, at most 200 characters, ending in "…" when cut. Control
// and Unicode Bidi_Control characters are stripped first so external stderr
// (such as a logind inhibitor's who/why) cannot spoof text direction or hide
// behind invisible padding. Counted in code points, so a cut never splits a
// character. Spread, not Array.from: Quickshell's engine gives UTF-16 units
// for Array.from(string).
function errorLine(text) {
  var cleaned = String(text || "").replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, "")
  var line = cleaned.trim().split(/[\r\n\u2028\u2029]/)[0].replace(/\t/g, " ").trim()
  var chars = [...line]
  return chars.length > 200 ? chars.slice(0, 199).join("") + "…" : line
}

// Escape Desktop Notifications body markup characters so untrusted error text
// renders literally in notification daemons that parse Pango/HTML markup.
function escapeMarkup(text) {
  return String(text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
}

// Whether a command run as `timeout --kill-after=1s <limit> <command>` was
// stopped at its deadline. timeout exits 124 when the command ends on its
// SIGTERM. A command that ignores SIGTERM gets --kill-after's SIGKILL, which
// timeout sends to its whole process group, itself included: Quickshell
// reports a crash by signal 9, never code 137. A SIGKILL from elsewhere (the
// OOM killer), of timeout or of the command alone (timeout passes it on to
// itself), ends the same way, so that crash counts as the deadline only once
// the limit has passed.
function stoppedAtDeadline(exitCode, crashed, elapsedMs, limitMs) {
  return crashed ? exitCode === 9 && elapsedMs >= limitMs : exitCode === 124
}

// The inhibitor probe's result: logind's BlockInhibited property as busctl
// --json=short prints it ({ ok: true, value: "idle:sleep" }, see
// blockedByInhibitor), or { ok: false, error } when busctl failed or printed
// something else; a check stopped at its deadline is the caller's (see
// stoppedAtDeadline). A failed check is no answer: it never reads as "no
// inhibitor", which would let the computer sleep through one.
function readBlockInhibited(exitCode, text, errorText) {
  if (exitCode !== 0) {
    var detail = errorLine(errorText)
    return { ok: false, value: "", error: detail || "busctl exited " + exitCode }
  }
  var reply = null
  try { reply = JSON.parse(text) } catch (error) { reply = null }
  if (!reply || typeof reply.data !== "string") return { ok: false, value: "", error: "busctl's reply didn't parse" }
  return { ok: true, value: reply.data, error: "" }
}

// The app inhibitor check's result: `omarchy-shell idle status`, the stock
// idle service's status. From Omarchy 4.6 it lists in appInhibitors the apps
// holding an org.freedesktop.ScreenSaver inhibit (browsers and players; the
// service owns that D-Bus name and turns its own idle timers off while any is
// held). Returns { ok, state, inhibitors, error }:
// - "inhibited" or "none" from a 4.6 reply; inhibitors lists who (app and
//   reason through errorLine, as they come from any app on the session bus);
// - "unsupported": a reply without appInhibitors, Omarchy 4.5, where nothing
//   owns the D-Bus name, so no such inhibit can be held;
// - "no-idle-service": omarchy-shell's "Target not found.", the stock idle
//   service isn't loaded and its helper with it, so again nothing owns it;
// - ok false for anything else (the shell not responding, a reply that isn't
//   the status object). A failed check never reads as "none". A check
//   stopped at its deadline or cut at the output bound is the caller's.
function readAppInhibitors(exitCode, text, errorText) {
  if (exitCode !== 0) {
    var detail = errorLine(errorText)
    if (exitCode === 1 && String(errorText || "").trim() === "Target not found.") return { ok: true, state: "no-idle-service", inhibitors: [], error: "" }
    return { ok: false, state: "", inhibitors: [], error: detail || "omarchy-shell exited " + exitCode }
  }
  var reply = null
  try { reply = JSON.parse(text) } catch (error) { reply = null }
  if (!reply || typeof reply !== "object" || Array.isArray(reply))
    return { ok: false, state: "", inhibitors: [], error: "the idle status didn't parse" }
  if (!Object.prototype.hasOwnProperty.call(reply, "appInhibitors")) {
    // 4.5 reports a screensaver window count. An incomplete 4.6 reply must defer sleep.
    if (typeof reply.enabled === "boolean" && Number.isInteger(reply.screensaverWindows) && reply.screensaverWindows >= 0)
      return { ok: true, state: "unsupported", inhibitors: [], error: "" }
    return { ok: false, state: "", inhibitors: [], error: "the idle status has no inhibitor information" }
  }
  var list = reply.appInhibitors
  if (!Array.isArray(list))
    return { ok: false, state: "", inhibitors: [], error: "the idle status's appInhibitors isn't a list" }
  // Every entry counts, even one this can't describe: it is still an inhibit.
  var inhibitors = list.map(function(entry) {
    var item = entry && typeof entry === "object" ? entry : {}
    return { app: errorLine(typeof item.app === "string" ? item.app : ""), reason: errorLine(typeof item.reason === "string" ? item.reason : "") }
  })
  return { ok: true, state: inhibitors.length ? "inhibited" : "none", inhibitors: inhibitors, error: "" }
}

// Answers from logind's Can* methods: "yes", "challenge" (allowed after
// authentication), "no", "na". Unknown answers (probe failed) are trusted
// and left to systemctl. An unavailable action falls back to suspend.
function usable(answer) {
  return answer === undefined || answer === null || answer === "" || answer === "yes" || answer === "challenge"
}

// "auto" uses suspend-then-hibernate only when logind says plainly "yes"
// (hibernation set up with swap and resume), otherwise plain suspend; it is
// never a fallback, so it never notifies. Explicit actions are kept when
// usable and otherwise fall back to suspend (one notification).
function chooseAction(configured, answers) {
  var support = answers || {}
  if (configured === "auto") {
    if (support["suspend-then-hibernate"] === "yes") return { action: "suspend-then-hibernate", fallback: false }
    return { action: usable(support["suspend"]) ? "suspend" : "", fallback: false }
  }
  if (usable(support[configured])) return { action: configured, fallback: false }
  if (configured !== "suspend" && usable(support["suspend"])) return { action: "suspend", fallback: true }
  return { action: "", fallback: false }
}

// Retry while still idle: one minute after a wake without input or a
// deferral, doubling after each failure up to fifteen minutes.
function retryDelayMs(failures, baseMs) {
  var base = baseMs || 60000
  var n = Math.max(0, Math.min(4, Number(failures) || 0))
  return Math.min(base * Math.pow(2, n), base * 15)
}

// The sleep request's watchdog counts time awake only (Qt timers run on
// CLOCK_MONOTONIC). Fired with the wall clock well past that budget, the
// computer slept (or the clock moved) while systemctl ran: the request took
// effect. A clock set back reads as no sleep.
function sleptDuring(wallElapsedMs, budgetMs) {
  return Number(wallElapsedMs) > Number(budgetMs) + 30000
}

if (typeof module !== "undefined") module.exports = {
  defaults: defaults, parseConfig: parseConfig, allowed: allowed, active: active,
  sameConfiguration: sameConfiguration, parsesAsJson: parsesAsJson, mediaPlaying: mediaPlaying,
  blockedByInhibitor: blockedByInhibitor, chooseAction: chooseAction, retryDelayMs: retryDelayMs,
  sleptDuring: sleptDuring, parseActionSupport: parseActionSupport, readBlockInhibited: readBlockInhibited,
  readAppInhibitors: readAppInhibitors,
  errorLine: errorLine, escapeMarkup: escapeMarkup,
  ACTIONS: ACTIONS, CHOICES: CHOICES, CAN_METHODS: CAN_METHODS
}
