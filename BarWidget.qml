pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "I18n.js" as I18n
import "corners.js" as Corners

// Bar indicator for local LLMs. Dim chip while nothing is loaded; accent chip
// plus resident GPU memory while a runtime holds a model; the chip pulses
// while the GPU is generating. Left click opens the detail panel.
Ui.BarWidget {
  id: root
  moduleName: "ubruckhaus.llm-usage"

  property var stats: ({})
  // Push every snapshot into the panel; never let it read from an older widget instance.
  onStatsChanged: if (panelLoader.item && "stats" in panelLoader.item) panelLoader.item.stats = root.stats
  readonly property bool active: stats.active === true
  readonly property bool busy: stats.busy === true
  readonly property string scriptDir: Qt.resolvedUrl("scripts").toString().replace(/^file:\/\//, "")

  function gib(bytes) { return (Number(bytes || 0) / 1073741824).toFixed(1) }

  // Share of the primary model's context window in use, or -1 when unknown.
  readonly property real contextFraction: {
    var primary = stats.primary
    if (!active || !primary || !primary.context || primary.context_used === null || primary.context_used === undefined) return -1
    return Math.max(0, Math.min(1, primary.context_used / primary.context))
  }
  // Context level in the theme's named colours: green < 50 % ≤ yellow < 75 % ≤ orange < 90 % ≤ red.
  property var levelPalette: ({ green: "#9cba64", yellow: "#d9ab5e", orange: "#e09355", red: "#db6c4f" })
  function levelColor(fraction) {
    return fraction < 0 ? Commons.Color.accent
      : fraction >= 0.9 ? levelPalette.red
      : fraction >= 0.75 ? levelPalette.orange
      : fraction >= 0.5 ? levelPalette.yellow
      : levelPalette.green
  }
  readonly property color contextColor: levelColor(contextFraction)

  FileView {
    id: themeColors
    path: Commons.Color.currentThemePath + "/colors.toml"
    printErrors: false
    onLoaded: {
      var found = {}
      var lines = text().split("\n")
      for (var i = 0; i < lines.length; i++) {
        var match = lines[i].match(/^\s*(green|yellow|orange|red)\s*=\s*["']?(#[0-9A-Fa-f]{6})["']?/)
        if (match) found[match[1]] = match[2]
      }
      var merged = {}
      for (var key in root.levelPalette) merged[key] = found[key] || root.levelPalette[key]
      root.levelPalette = merged
    }
  }
  // A theme switch changes the accent; re-read the named colours with it.
  Connections {
    target: Commons.Color
    function onAccentChanged() { themeColors.reload() }
  }

  // Interface language: the system's unless one is picked in the panel's
  // settings (stored in this widget's own shell.json entry).
  readonly property string systemLang: I18n.systemLanguage(Quickshell.env("LC_ALL"), Quickshell.env("LC_MESSAGES"), Quickshell.env("LANG"))
  readonly property string languageSetting: String(root.setting("language", "auto"))
  readonly property string lang: I18n.resolve(languageSetting, systemLang)
  function t(key, args) { return I18n.tr(lang, key, args) }
  function tn(key, n, args) { return I18n.trn(lang, key, n, args) }
  function setLanguage(code) {
    if (!root.bar || !root.bar.shell || typeof root.bar.shell.updateEntryInline !== "function") return
    var next = Object.assign({}, root.settings || {})
    if (code === "auto") delete next.language
    else next.language = code
    root.bar.shell.updateEntryInline(root.moduleName, next)
  }

  // Corners of the panel's cards and controls, and the F12 screenshot key (settings page);
  // both live in this widget's shell.json entry like the language, the defaults as no key.
  readonly property string cornersSetting: Corners.choice(String(root.setting("corners", "windows")))
  readonly property var corners: Corners.sizes(cornersSetting, Style.cornerRadius)
  readonly property bool screenshotKey: root.setting("screenshotKey", true) !== false
  function saveSetting(key, value, fallback) {
    if (!root.bar || !root.bar.shell || typeof root.bar.shell.updateEntryInline !== "function") return
    var next = Object.assign({}, root.settings || {})
    if (value === fallback) delete next[key]
    else next[key] = value
    root.bar.shell.updateEntryInline(root.moduleName, next)
  }
  function setCorners(code) { saveSetting("corners", Corners.choice(code), "windows") }
  function setScreenshotKey(on) { saveSetting("screenshotKey", on === true, true) }

  // Refresh interval (settings page): seconds between the collector's snapshots while
  // the panel is closed, stored as "refreshInterval" (the default 5 s as no key). While
  // the panel is open the collector runs every 2 s (live figures) and is asked for fresh
  // model lists on opening; see scripts/llm-monitor.py (main, list_json).
  readonly property var refreshChoices: [2, 5, 10, 30, 60]
  readonly property int refreshDefault: 5
  readonly property int refreshSetting: {
    var value = Number(root.setting("refreshInterval", refreshDefault))
    return refreshChoices.indexOf(value) >= 0 ? value : refreshDefault
  }
  readonly property int pollInterval: root.opened ? Math.min(2, refreshSetting) : refreshSetting
  function setRefreshInterval(seconds) {
    var value = Number(seconds)
    saveSetting("refreshInterval", refreshChoices.indexOf(value) >= 0 ? value : refreshDefault, refreshDefault)
  }
  // Written only once the collector has started (ready); the interval goes first, so
  // an opened panel's "refresh" is followed by 2 s snapshots, whatever order QML
  // notifies the two changes in (the collector also applies every line it reads).
  function sendInterval() {
    if (collector.running && collector.ready) collector.write("interval " + root.pollInterval + "\n")
  }
  onPollIntervalChanged: sendInterval()

  // Runtime HTTP API polling (settings page): seconds between cached model-list
  // requests (30 s .. 10 min, default 60 s as no key), or 0 ("Off") to disable all
  // local HTTP requests and port probes to runtimes.
  readonly property var apiPollChoices: [0, 30, 60, 120, 300, 600]
  readonly property int apiPollDefault: 60
  readonly property int apiPollSetting: {
    var value = Number(root.setting("apiPollInterval", apiPollDefault))
    return apiPollChoices.indexOf(value) >= 0 ? value : apiPollDefault
  }
  function setApiPollInterval(seconds) {
    var value = Number(seconds)
    saveSetting("apiPollInterval", apiPollChoices.indexOf(value) >= 0 ? value : apiPollDefault, apiPollDefault)
  }
  function sendApiPollInterval() {
    if (collector.running && collector.ready) collector.write("list-interval " + root.apiPollSetting + "\n")
  }
  onApiPollSettingChanged: sendApiPollInterval()

  onOpenedChanged: if (root.opened && collector.running && collector.ready) {
    sendInterval()
    collector.write("refresh\n")
  }

  readonly property string barText: {
    if (!active) return "󰘚"
    // "!" marks model memory that was evicted from VRAM (overcommitted GPU).
    return "󰘚 " + gib(stats.llm_vram) + "G" + ((stats.llm_spilled || 0) > 268435456 ? "!" : "")
      + (contextFraction >= 0 ? " " + Math.round(contextFraction * 100) + "%" : "")
  }
  readonly property string summary: {
    var gpu = stats.gpu || {}
    var vram = t("tipBarShows", [gib(stats.llm_vram)]) + "\n"
      + t("tipGpuTotal", [gib(gpu.vram_used), gib(gpu.vram_total), gib(stats.other_vram)])
    if (!active || !stats.primary) return t("noLlm") + "\n" + vram
    var primary = stats.primary
    var context = primary.context && primary.context_used !== null && primary.context_used !== undefined
      ? t("tipContext", [primary.context_used, primary.context, Math.round(100 * primary.context_used / primary.context)]) + "\n"
      : ""
    var speed = primary.speed && (primary.speed.now || primary.speed.avg)
      ? t("tipSpeed", [(primary.speed.now ? t("tokNow", [primary.speed.now.toFixed(1)]) : t("idle"))
        + (primary.speed.avg ? " · " + t("avgN", [primary.speed.avg.toFixed(1)]) : "")
        + (primary.speed.count ? " (" + t("minMax", [primary.speed.min.toFixed(1), primary.speed.max.toFixed(1)]) + ")" : "")]) + "\n"
      : ""
    return primary.runtime + (primary.model ? " · " + primary.model : "") + "\n" + (busy ? t("generatingDot") : "") + context + speed + vram
  }

  // One collector streams a JSON snapshot every pollInterval seconds. It never starts
  // a runtime; it only reads /proc, sysfs and (unless disabled) the runtimes' local APIs.
  // Its stdin takes "interval <s>", "list-interval <s>" and "refresh" lines.
  Process {
    id: collector
    command: ["python3", root.scriptDir + "/llm-monitor.py",
      "--interval", String(root.refreshSetting),
      "--list-interval", String(root.apiPollSetting)]
    running: true
    stdinEnabled: true
    property bool ready: false
    onStarted: { ready = true; root.sendInterval(); root.sendApiPollInterval() }
    stdout: SplitParser {
      onRead: function(line) {
        try {
          var data = JSON.parse(line)
          if (!data.error) root.stats = data
        } catch (e) { /* partial line during shutdown */ }
      }
    }
    onExited: { ready = false; restart.start() }
  }
  Timer { id: restart; interval: 5000; onTriggered: collector.running = true }

  function injectPanel() {
    var target = panelLoader.item
    if (!target) return
    if ("bar" in target) target.bar = root.bar
    if ("anchorItem" in target) target.anchorItem = button
    if ("hostWidget" in target) target.hostWidget = root
    if ("stats" in target) target.stats = root.stats
  }

  // Shape contract for shell summon/hide/toggle routing (see omarchy.weather).
  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false
  readonly property bool popoutSwitchClosing: panelLoader.item ? panelLoader.item.popoutSwitchClosing === true : false
  function open() { if (panelLoader.item) panelLoader.item.open() }
  function close() { if (panelLoader.item) panelLoader.item.close() }
  function toggle() { if (panelLoader.item) panelLoader.item.toggle() }
  function closeForPopoutSwitch() { if (panelLoader.item) panelLoader.item.closeForPopoutSwitch() }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight
  onBarChanged: injectPanel()

  Loader {
    id: panelLoader
    active: true
    // A per-load query defeats the QML component cache, so a plugin hot reload
    // also picks up a changed Panel.qml instead of an old compiled copy.
    source: Qt.resolvedUrl("Panel.qml") + "?load=" + Date.now()
    visible: false
    onLoaded: { root.injectPanel(); Qt.callLater(root.injectPanel) }
  }

  // 0..1 glow while generating; drives the chip colour.
  property real glow: 0
  SequentialAnimation on glow {
    running: root.busy
    loops: Animation.Infinite
    NumberAnimation { to: 1; duration: 650; easing.type: Easing.InOutSine }
    NumberAnimation { to: 0; duration: 650; easing.type: Easing.InOutSine }
    onRunningChanged: if (!running) root.glow = 0
  }

  Ui.WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barText
    dimmed: !root.active
    readonly property color base: root.bar ? root.bar.barForeground : Commons.Color.foreground
    foreground: root.active ? Qt.tint(root.contextColor, Qt.rgba(base.r, base.g, base.b, root.glow * 0.75)) : base
    tooltipText: root.opened ? "" : root.summary
    onPressed: function(code) {
      if (code === Qt.LeftButton) root.toggle()
      else if (code === Qt.RightButton && root.bar) root.bar.run("omarchy-launch-or-focus-tui btop")
    }

    // Context fill under the chip: grows with the tokens in use, coloured by level.
    Rectangle {
      visible: root.contextFraction >= 0 && !(root.bar && root.bar.vertical)
      anchors.bottom: parent.bottom
      anchors.bottomMargin: Style.space(3)
      x: Style.space(6)
      width: (parent.width - 2 * x) * Math.max(0.03, root.contextFraction)
      height: Style.space(2)
      radius: Math.min(root.corners.small, height / 2)
      color: root.contextColor
      Behavior on width { NumberAnimation { duration: 400; easing.type: Easing.OutCubic } }
      Behavior on color { ColorAnimation { duration: 400 } }
    }
  }
}
