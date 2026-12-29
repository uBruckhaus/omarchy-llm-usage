pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "I18n.js" as I18n
import "corners.js" as Corners

// Detail popup: GPU memory split into "held by LLM runtimes" and "everything
// else", GPU load/temperature/power, system CPU/RAM, then one block per runtime
// with its loaded model(s), context, VRAM, CPU, RAM and connected clients.
Panel {
  id: root
  moduleName: "ubruckhaus.llm-usage"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  readonly property var barIdentity: hostWidget || root
  property var stats: ({})  // pushed by BarWidget on every snapshot
  readonly property var gpu: stats.gpu || ({})
  readonly property var system: stats.system || ({})
  readonly property var runtimes: (stats.runtimes || []).filter(function(r) { return r.installed !== false })
  readonly property color fg: Commons.Color.popups.text
  readonly property color dim: Qt.darker(fg, 1.45)
  readonly property string font: root.bar ? root.bar.fontFamily : Style.font.family

  function gib(bytes) { return (Number(bytes || 0) / 1073741824).toFixed(1) }
  function pct(value) { return value === null || value === undefined ? "—" : Math.round(value) + "%" }
  function ctx(value) {
    if (!value) return ""
    return t("ctx", [value >= 1024 ? Math.round(value / 1024) + "k" : value])
  }
  // Same green / yellow / orange / red levels as the bar chip.
  function levelColor(fraction) {
    return root.hostWidget && root.hostWidget.levelColor ? root.hostWidget.levelColor(fraction) : Commons.Color.accent
  }
  function rate(value) { return value === null || value === undefined ? "—" : value.toFixed(value >= 100 ? 0 : 1) }
  readonly property var genSpeed: (root.stats.primary || {}).speed || null
  function tokens(value) {
    value = Number(value || 0)
    return value >= 1000 ? (value / 1000).toFixed(value >= 10000 ? 0 : 1) + "k" : String(value)
  }
  function runtimeState(runtime) {
    if (!runtime.running) return t("stopped")
    var resident = runtime.models.filter(function(model) { return model.state !== "sleeping" }).length
    if (resident) return tn("modelsLoaded", resident)
    if (runtime.models.length) return t("modelSleeping")
    return t("runningNoModel")
  }
  function stateName(state) {
    var key = { sleeping: "stateSleeping", loading: "stateLoading", unloaded: "stateUnloaded" }[state]
    return key ? t(key) : state
  }

  // Settings page (gear in the header). Back with the button, Backspace or Esc.
  property bool settingsOpen: false
  property bool infoOpen: false
  readonly property string lang: hostWidget ? hostWidget.lang : "en"
  readonly property string languageSetting: hostWidget ? hostWidget.languageSetting : "auto"
  readonly property string systemLang: hostWidget ? hostWidget.systemLang : "en"
  function t(key, args) { return I18n.tr(lang, key, args) }
  function tn(key, n, args) { return I18n.trn(lang, key, n, args) }

  // Corners (radius: cards, popups; control: buttons, drop-downs, fields; small: tracks,
  // swatches; pill: round dots or square ones) and the F12 screenshot key, from the widget's
  // shell.json entry. The panel's frame is the shell's card and keeps Style.cornerRadius.
  readonly property string cornersSetting: hostWidget ? hostWidget.cornersSetting : "windows"
  readonly property var corners: Corners.sizes(cornersSetting, Style.cornerRadius)
  readonly property bool screenshotKey: hostWidget ? hostWidget.screenshotKey : true
  readonly property real settingsLabelWidth: Style.space(130)

  function open() { root.controller.show() }
  function close() { root.infoOpen = false; root.controller.hide(); root.settingsOpen = false }
  function toggle() { if (root.opened) root.close(); else root.open() }

  component Meter: Item {
    id: meter
    property string label: ""
    property string value: ""
    property real fraction: 0
    property real highlight: 0     // part of the fraction drawn in the accent colour
    width: parent ? parent.width : 200
    height: meterLabel.height + Style.space(10)
    Text {
      textFormat: Text.PlainText
      id: meterLabel
      text: meter.label
      color: root.dim
      font.family: root.font
      font.pixelSize: Style.font.caption
    }
    Text {
      textFormat: Text.PlainText
      anchors.right: parent.right
      text: meter.value
      color: root.fg
      font.family: root.font
      font.pixelSize: Style.font.caption
    }
    Rectangle {
      id: track
      anchors.bottom: parent.bottom
      width: parent.width
      height: Style.space(5)
      radius: Math.min(root.corners.small, height / 2)
      color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.12)
      Rectangle {
        width: parent.width * Math.max(0, Math.min(1, meter.fraction))
        height: parent.height
        radius: parent.radius
        color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.45)
      }
      Rectangle {
        width: parent.width * Math.max(0, Math.min(1, meter.highlight))
        height: parent.height
        radius: parent.radius
        color: Commons.Color.accent
      }
    }
  }

  // See-through with the window style (Theme Manager → Settings).
  PopupGlass { inside: shot; active: panel.open }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(400))
    // At least as tall as the screenshot note overlay while it shows.
    contentHeight: panel.fittedContentHeight(Math.max(column.implicitHeight, shot.neededHeight))

    // F12: a screenshot of this panel into ~/Pictures/LLM Monitor, then an optional note
    // (PanelShot.qml, shared; the keys the catcher leaves alone come up to it).
    PanelShot {
      id: shot
      anchors.fill: parent
      pluginId: "ubruckhaus.llm-usage"
      folderName: "LLM Monitor"
      active: root.screenshotKey
      panelOpen: root.opened
      returnFocus: keyCatcher
      lang: root.lang
      fg: root.fg
      dim: root.dim
      fontFamily: root.font
      corners: root.corners

      PanelKeyCatcher {
        id: keyCatcher
        anchors.fill: parent
        // Typing in the note overlay must reach its field.
        blocked: shot.overlayOpen
        onCloseRequested: { if (root.infoOpen) root.infoOpen = false; else if (root.settingsOpen) root.settingsOpen = false; else root.close() }
        onTextKey: function(text) {
          if (text === "\b" && root.infoOpen) { root.infoOpen = false; return } if (text === "\b" && root.settingsOpen) root.settingsOpen = false }
        onTabRequested: function(direction) { root.switchPanel(direction) }

        Flickable {
          id: scroller
          anchors.fill: parent
          contentWidth: width
          contentHeight: column.implicitHeight
          clip: true
          boundsBehavior: Flickable.StopAtBounds
          interactive: contentHeight > height

          Column {
            id: column
            width: scroller.width
            spacing: Style.space(10)

            PanelHero {
              foreground: root.fg
              fontFamily: root.font
              title: "LLM Monitor"
              meta: root.stats.primary
                ? root.stats.primary.runtime + (root.stats.primary.model ? " · " + root.stats.primary.model : "")
                : root.t("noModel")
              detail: root.stats.busy ? root.t("generating") : (root.stats.active ? root.t("idle") : "")
              trailingControl: Component {
                // As tall as the hero text, with the gear centred on the title
                // row so it lines up with the detail pill.
                Item {
                  visible: !root.settingsOpen && !root.infoOpen
                  implicitWidth: gearButton.x + gearButton.width
                  implicitHeight: heroTitle.implicitHeight + Style.space(2) + heroMeta.implicitHeight
                  Text { id: heroTitle; visible: false; textFormat: Text.PlainText; text: "W"; font.family: root.font; font.pixelSize: Style.font.title; font.bold: true }
                  Text { id: heroBody; visible: false; textFormat: Text.PlainText; text: "W"; font.family: root.font; font.pixelSize: Style.font.body; font.bold: true }
                  Text { id: heroMeta; visible: false; textFormat: Text.PlainText; text: "W"; font.family: root.font; font.pixelSize: Style.font.caption; font.bold: true }
                  Button {
                    id: infoButton
                    x: 0
                    y: gearButton.y
                    height: gearButton.height
                    width: height
                    iconText: "\u{F02FC}"
                    bordered: true
                    radius: root.corners.control
                    iconSize: Style.font.body
                    horizontalPadding: Style.space(4)
                    verticalPadding: Style.space(1)
                    foreground: root.fg
                    fontFamily: root.font
                    tooltipText: root.t("information")
                    onClicked: root.infoOpen = true
                  }
                  Button {
                    id: gearButton
                    x: infoButton.x + infoButton.width + Style.space(6)
                    y: Math.round((heroTitle.implicitHeight - height) / 2)
                    // The pill is its body text plus Style.space(4); a square gear of that height.
                    height: heroBody.implicitHeight + Style.space(4)
                    width: height
                    iconText: "\udb81\udc93"
                    bordered: true
                    radius: root.corners.control
                    iconSize: Style.font.body
                    horizontalPadding: Style.space(4)
                    verticalPadding: Style.space(1)
                    foreground: root.fg
                    fontFamily: root.font
                    tooltipText: root.t("settings")
                    onClicked: root.settingsOpen = true
                  }
                }
              }
              iconComponent: Component {
                Text {
                  textFormat: Text.PlainText
                  text: "󰘚"
                  color: root.stats.active ? Commons.Color.accent : root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.display
                }
              }
            }


            // ---------------------------------------------------------------- information
            Column {
              visible: root.infoOpen
              width: parent.width
              spacing: Style.space(12)

              PanelSeparator { width: parent.width; foreground: root.fg }

              Row {
                spacing: Style.space(12)
                Button {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.t("back") + " · \u232b"
                  iconText: "\udb80\udc4d"
                  bordered: true
                  radius: root.corners.control
                  foreground: root.fg
                  fontFamily: root.font
                  tooltipText: root.t("backTip")
                  onClicked: root.infoOpen = false
                }
                Text {
                  anchors.verticalCenter: parent.verticalCenter
                  textFormat: Text.PlainText
                  text: root.t("information").toUpperCase()
                  color: root.fg
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  font.letterSpacing: 1
                }
              }
              PanelSeparator { width: parent.width; foreground: root.fg }

              MorePlugins {
                width: parent.width
                separated: false
                ownId: "ubruckhaus.llm-usage"
                // The list from the marketplace's catalog when the page shows (plugin_catalog.py).
                catalogScript: decodeURIComponent(Qt.resolvedUrl("plugin_catalog.py").toString().replace(/^file:\/\//, ""))
                lang: root.lang
                fg: root.fg
                dim: root.dim
                fontFamily: root.font
                cardRadius: root.corners.radius
                tileRadius: root.corners.control
                onOpened: root.close()
              }
            }

            // ---------------------------------------------------------------- settings
            Column {
              visible: root.settingsOpen
              width: parent.width
              spacing: Style.space(12)

              PanelSeparator { width: parent.width; foreground: root.fg }

              Row {
                spacing: Style.space(12)
                Button {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.t("back") + " · \u232b"
                  iconText: "\udb80\udc4d"
                  bordered: true
                  radius: root.corners.control
                  foreground: root.fg
                  fontFamily: root.font
                  tooltipText: root.t("backTip")
                  onClicked: root.settingsOpen = false
                }
                Text {
                  anchors.verticalCenter: parent.verticalCenter
                  textFormat: Text.PlainText
                  text: root.t("settings").toUpperCase()
                  color: root.fg
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  font.letterSpacing: 1
                }
              }
              PanelSeparator { width: parent.width; foreground: root.fg }

              Row {
                spacing: Style.space(10)
                Text {
                  id: languageLabel
                  anchors.verticalCenter: parent.verticalCenter
                  width: root.settingsLabelWidth
                  textFormat: Text.PlainText
                  text: root.t("language")
                  wrapMode: Text.WordWrap
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
                CompactDropdown {
                  id: languagePicker
                  anchors.verticalCenter: parent.verticalCenter
                  // Wide enough for the longest option, plus padding and the chevron.
                  width: fitWidth
                  fontSize: Style.font.caption
                  rowHeight: languageLabel.implicitHeight + Style.space(6)
                  popupRowHeight: languageLabel.implicitHeight + Style.space(8)
                  controlRadius: root.corners.control
                  popupRadius: root.corners.radius
                  showLabel: false
                  fontFamily: root.font
                  options: [{ value: "auto", label: root.t("systemLanguage", [I18n.languageName(root.systemLang)]) }]
                    .concat(I18n.LANGUAGES.map(function(l) { return { value: l.code, label: l.name } }))
                  value: root.languageSetting
                  // Picking cuts the value binding inside the dropdown; restore it.
                  onChanged: function(picked) {
                    if (root.hostWidget) root.hostWidget.setLanguage(picked)
                    languagePicker.value = Qt.binding(function() { return root.languageSetting })
                  }
                }
              }

              // How often the collector asks the runtimes while the panel is closed
              // (BarWidget.refreshSetting); open, it runs every 2 s.
              Column {
                width: parent.width
                spacing: Style.space(4)
                Row {
                  spacing: Style.space(10)
                  Text {
                    id: refreshLabel
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.settingsLabelWidth
                    textFormat: Text.PlainText
                    text: root.t("refreshInterval")
                    wrapMode: Text.WordWrap
                    color: root.dim
                    font.family: root.font
                    font.pixelSize: Style.font.caption
                  }
                  CompactDropdown {
                    id: refreshPicker
                    anchors.verticalCenter: parent.verticalCenter
                    width: fitWidth
                    fontSize: Style.font.caption
                    rowHeight: refreshLabel.implicitHeight + Style.space(6)
                    popupRowHeight: refreshLabel.implicitHeight + Style.space(8)
                    controlRadius: root.corners.control
                    popupRadius: root.corners.radius
                    showLabel: false
                    fontFamily: root.font
                    options: (root.hostWidget ? root.hostWidget.refreshChoices : [2, 5, 10, 30, 60])
                      .map(function(seconds) { return { value: String(seconds), label: root.t("refreshEvery", [seconds]) } })
                    value: String(root.hostWidget ? root.hostWidget.refreshSetting : 5)
                    onChanged: function(picked) {
                      if (root.hostWidget) root.hostWidget.setRefreshInterval(Number(picked))
                      refreshPicker.value = Qt.binding(function() { return String(root.hostWidget ? root.hostWidget.refreshSetting : 5) })
                    }
                  }
                }
                Text {
                  x: root.settingsLabelWidth + Style.space(10)
                  width: parent.width - x
                  textFormat: Text.PlainText
                  text: root.t("refreshIntervalHint")
                  wrapMode: Text.WordWrap
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
              }

              // How often model lists are asked from local runtime HTTP APIs, or Off
              // to skip all local HTTP requests and port probes (BarWidget.apiPollSetting).
              Column {
                width: parent.width
                spacing: Style.space(4)
                Row {
                  spacing: Style.space(10)
                  Text {
                    id: apiPollLabel
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.settingsLabelWidth
                    textFormat: Text.PlainText
                    text: root.t("apiPollInterval")
                    wrapMode: Text.WordWrap
                    color: root.dim
                    font.family: root.font
                    font.pixelSize: Style.font.caption
                  }
                  CompactDropdown {
                    id: apiPollPicker
                    anchors.verticalCenter: parent.verticalCenter
                    width: fitWidth
                    fontSize: Style.font.caption
                    rowHeight: apiPollLabel.implicitHeight + Style.space(6)
                    popupRowHeight: apiPollLabel.implicitHeight + Style.space(8)
                    controlRadius: root.corners.control
                    popupRadius: root.corners.radius
                    showLabel: false
                    fontFamily: root.font
                    options: (root.hostWidget ? root.hostWidget.apiPollChoices : [0, 30, 60, 120, 300, 600])
                      .map(function(seconds) {
                        return {
                          value: String(seconds),
                          label: seconds === 0 ? root.t("apiPollOff")
                            : seconds >= 60 ? root.t("apiPollEveryMin", [Math.round(seconds / 60)])
                            : root.t("refreshEvery", [seconds])
                        }
                      })
                    value: String(root.hostWidget ? root.hostWidget.apiPollSetting : 60)
                    onChanged: function(picked) {
                      if (root.hostWidget) root.hostWidget.setApiPollInterval(Number(picked))
                      apiPollPicker.value = Qt.binding(function() { return String(root.hostWidget ? root.hostWidget.apiPollSetting : 60) })
                    }
                  }
                }
                Text {
                  x: root.settingsLabelWidth + Style.space(10)
                  width: parent.width - x
                  textFormat: Text.PlainText
                  text: root.t("apiPollHint")
                  wrapMode: Text.WordWrap
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
              }

              // Corners of the cards and controls; "Like windows" is Hyprland's rounding.
              Column {
                width: parent.width
                spacing: Style.space(4)
                Row {
                  spacing: Style.space(10)
                  Text {
                    id: cornersLabel
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.settingsLabelWidth
                    textFormat: Text.PlainText
                    text: root.t("corners")
                    wrapMode: Text.WordWrap
                    color: root.dim
                    font.family: root.font
                    font.pixelSize: Style.font.caption
                  }
                  CompactDropdown {
                    id: cornersPicker
                    anchors.verticalCenter: parent.verticalCenter
                    width: fitWidth
                    fontSize: Style.font.caption
                    rowHeight: cornersLabel.implicitHeight + Style.space(6)
                    popupRowHeight: cornersLabel.implicitHeight + Style.space(8)
                    controlRadius: root.corners.control
                    popupRadius: root.corners.radius
                    showLabel: false
                    fontFamily: root.font
                    options: Corners.options(root.t, Style.cornerRadius)
                    value: root.cornersSetting
                    onChanged: function(picked) {
                      if (root.hostWidget) root.hostWidget.setCorners(picked)
                      cornersPicker.value = Qt.binding(function() { return root.cornersSetting })
                    }
                  }
                }
                Text {
                  x: root.settingsLabelWidth + Style.space(10)
                  width: parent.width - x
                  textFormat: Text.PlainText
                  text: root.t("cornersHint")
                  wrapMode: Text.WordWrap
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
              }

              // F12 saves a screenshot of this panel (PanelShot.qml); on by default.
              Column {
                width: parent.width
                spacing: Style.space(4)
                Item {
                  width: parent.width
                  height: Math.max(shotLabel.implicitHeight, shotToggle.implicitHeight)
                  Text {
                    id: shotLabel
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.settingsLabelWidth
                    textFormat: Text.PlainText
                    text: root.t("shotKey")
                    wrapMode: Text.WordWrap
                    color: root.dim
                    font.family: root.font
                    font.pixelSize: Style.font.caption
                  }
                  ToggleSwitch {
                    id: shotToggle
                    x: root.settingsLabelWidth + Style.space(10)
                    anchors.verticalCenter: parent.verticalCenter
                    cursorRing: false
                    rounded: root.corners.pill > 0
                    checked: root.screenshotKey
                    foreground: root.fg
                    onToggled: if (root.hostWidget) root.hostWidget.setScreenshotKey(!root.screenshotKey)
                  }
                }
                Text {
                  x: root.settingsLabelWidth + Style.space(10)
                  width: parent.width - x
                  textFormat: Text.PlainText
                  text: root.t("shotKeyHint", ["LLM Monitor"])
                  wrapMode: Text.WordWrap
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
              }
            }

            // ---------------------------------------------------------------- main view
            Column {
              visible: !root.settingsOpen && !root.infoOpen
              width: parent.width
              spacing: Style.space(10)

              PanelSeparator { width: parent.width; foreground: root.fg }
              PanelSectionHeader { text: root.t("gpuMemory").toUpperCase(); foreground: root.fg; fontFamily: root.font }

              // Total in use, then one stacked bar split into LLM / desktop & apps / free,
              // with a legend. The bar icon shows only the LLM part, and says so here.
              Item {
                width: parent.width
                height: totalText.height
                Text {
                  textFormat: Text.PlainText
                  id: totalText
                  text: root.t("ofInUse", [root.gib(root.gpu.vram_used), root.gib(root.gpu.vram_total)])
                  color: root.fg
                  font.family: root.font
                  font.pixelSize: Style.font.body
                  font.bold: true
                }
                Text {
                  textFormat: Text.PlainText
                  anchors.right: parent.right
                  anchors.baseline: totalText.baseline
                  text: root.t("gibFree", [root.gib(Math.max(0, (root.gpu.vram_total || 0) - (root.gpu.vram_used || 0)))])
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
              }

              Rectangle {
                id: stack
                width: parent.width
                height: Style.space(10)
                radius: Math.min(root.corners.small, height / 2)
                clip: true
                color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.12)
                readonly property real total: root.gpu.vram_total || 1
                Row {
                  anchors.fill: parent
                  Rectangle {
                    width: stack.width * Math.min(1, (root.stats.llm_vram || 0) / stack.total)
                    height: parent.height
                    color: Commons.Color.accent
                  }
                  Rectangle {
                    width: stack.width * Math.min(1, (root.stats.other_vram || 0) / stack.total)
                    height: parent.height
                    color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.5)
                  }
                }
              }

              component LegendRow: Item {
                id: legend
                property color swatch: "transparent"
                property bool outlined: false
                property string name: ""
                property string amount: ""
                property string note: ""
                property real fraction: -1    // >= 0 draws a fill bar in the level colour
                width: parent ? parent.width : 300
                height: Math.max(legendName.height, legendNote.visible ? legendName.height + legendNote.height : 0)
                  + (fraction >= 0 ? Style.space(8) : 0)
                Rectangle {
                  id: swatchBox
                  y: (legendName.height - height) / 2
                  width: Style.space(10); height: width; radius: Math.min(root.corners.small, Style.space(2))
                  color: legend.outlined ? "transparent" : legend.swatch
                  border.width: legend.outlined ? 1 : 0
                  border.color: root.dim
                }
                Text {
                  textFormat: Text.PlainText
                  id: legendName
                  anchors.left: swatchBox.right
                  anchors.leftMargin: Style.space(8)
                  text: legend.name
                  color: root.fg
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
                Text {
                  textFormat: Text.PlainText
                  anchors.right: parent.right
                  text: legend.amount
                  color: root.fg
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
                Text {
                  textFormat: Text.PlainText
                  id: legendNote
                  visible: legend.note !== ""
                  anchors.top: legendName.bottom
                  anchors.left: legendName.left
                  anchors.right: parent.right
                  elide: Text.ElideRight
                  text: legend.note
                  color: root.dim
                  font.family: root.font
                  font.pixelSize: Style.font.caption
                }
                Rectangle {
                  visible: legend.fraction >= 0
                  anchors.bottom: parent.bottom
                  anchors.left: legendName.left
                  anchors.right: parent.right
                  height: Style.space(4)
                  radius: Math.min(root.corners.small, height / 2)
                  color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.12)
                  Rectangle {
                    width: parent.width * Math.max(0, Math.min(1, legend.fraction))
                    height: parent.height
                    radius: parent.radius
                    color: root.levelColor(legend.fraction)
                    Behavior on width { NumberAnimation { duration: 400; easing.type: Easing.OutCubic } }
                    Behavior on color { ColorAnimation { duration: 400 } }
                  }
                }
              }

              Column {
                width: parent.width
                spacing: Style.space(4)
                LegendRow {
                  swatch: Commons.Color.accent
                  name: root.t("llmModels")
                  amount: root.gib(root.stats.llm_vram) + " GiB"
                  note: root.t("shownInBar")
                }
                // The two buffers that fill while you work: the context (whole conversation)
                // and the reply being generated.
                LegendRow {
                  readonly property var p: root.stats.primary || ({})
                  readonly property real filled: p.context ? (p.context_used || 0) / p.context : 0
                  visible: !!p.context && p.context_used !== null && p.context_used !== undefined
                  swatch: root.levelColor(filled)
                  name: root.t("contextBuffer")
                  amount: Math.round(filled * 100) + "%"
                  note: root.t("tokensPct", [root.tokens(p.context_used), root.tokens(p.context), Math.round(filled * 100)])
                  fraction: filled
                }
                LegendRow {
                  readonly property var p: root.stats.primary || ({})
                  readonly property real filled: p.output_limit ? (p.output_used || 0) / p.output_limit : 0
                  visible: !!p.output_limit
                  swatch: root.levelColor(filled)
                  name: root.t("outputBuffer")
                  amount: Math.round(filled * 100) + "%"
                  note: root.t(p.generating ? "outGenerating" : "outLastReply",
                    [root.tokens(p.output_used), root.tokens(p.output_limit), Math.round(filled * 100)])
                  fraction: filled
                }
                LegendRow {
                  swatch: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.5)
                  name: root.t("desktopApps")
                  amount: root.gib(root.stats.other_vram) + " GiB"
                  note: (root.stats.other_apps || []).length
                    ? (root.stats.other_apps || []).map(function(app) { return app.name + " " + root.gib(app.vram) }).join(" · ")
                    : ""
                }
                LegendRow {
                  outlined: true
                  name: root.t("free")
                  amount: root.gib(Math.max(0, (root.gpu.vram_total || 0) - (root.gpu.vram_used || 0))) + " GiB"
                }
              }

              Text {
                textFormat: Text.PlainText
                visible: (root.stats.llm_spilled || 0) > 268435456
                width: parent.width
                wrapMode: Text.WordWrap
                text: root.t("spilled", [root.gib(root.stats.llm_spilled)])
                color: Commons.Color.urgent
                font.family: root.font
                font.pixelSize: Style.font.caption
              }
              PanelSectionHeader { text: root.t("gpuActivity").toUpperCase(); foreground: root.fg; fontFamily: root.font }
              Meter {
                label: root.t("load")
                value: root.pct(root.gpu.busy)
                  + (root.gpu.temp ? "  ·  " + Math.round(root.gpu.temp) + " °C" : "")
                  + (root.gpu.power ? "  ·  " + Math.round(root.gpu.power) + " W" : "")
                fraction: (root.gpu.busy || 0) / 100
              }

              // Generation speed of the loaded model: live while it writes, plus
              // min / avg / max over the replies since the monitor started watching it.
              Meter {
                visible: root.genSpeed !== null
                label: root.t("speed") + (!root.genSpeed ? ""
                  : root.genSpeed.count
                    ? "  ·  " + root.t("speedStats", [root.rate(root.genSpeed.min), root.rate(root.genSpeed.avg), root.rate(root.genSpeed.max)])
                    : root.genSpeed.avg ? "  ·  " + root.t("avgSinceLoad", [root.rate(root.genSpeed.avg)]) : "")
                value: root.genSpeed && root.genSpeed.now !== null && root.genSpeed.now !== undefined
                  ? root.t("tokPerSec", [root.rate(root.genSpeed.now)])
                  : (root.genSpeed && root.genSpeed.avg ? root.t("idle") : "")
                fraction: root.genSpeed && root.genSpeed.now ? root.genSpeed.now / Math.max(root.genSpeed.now, root.genSpeed.max || 0) : 0
              }

              PanelSectionHeader { text: root.t("system").toUpperCase(); foreground: root.fg; fontFamily: root.font }
              Meter {
                label: "CPU"
                value: root.pct(root.system.cpu)
                fraction: (root.system.cpu || 0) / 100
              }
              Meter {
                label: "RAM"
                value: root.gib(root.system.mem_used) + " / " + root.gib(root.system.mem_total) + " GiB"
                fraction: root.system.mem_total ? root.system.mem_used / root.system.mem_total : 0
              }

              PanelSeparator { width: parent.width; foreground: root.fg }
              PanelSectionHeader { text: root.t("runtimes").toUpperCase(); foreground: root.fg; fontFamily: root.font }

              Repeater {
                model: root.runtimes
                delegate: Column {
                  id: block
                  required property var modelData
                  width: column.width
                  spacing: Style.space(3)
                  readonly property bool loaded: modelData.models.some(function(model) { return model.state !== "sleeping" })

                  Item {
                    width: parent.width
                    height: runtimeName.height
                    Rectangle {
                      id: dot
                      anchors.verticalCenter: parent.verticalCenter
                      width: Style.space(8); height: width; radius: Math.min(root.corners.pill, width / 2)
                      color: block.loaded ? Commons.Color.accent : (block.modelData.running ? root.dim : "transparent")
                      border.width: 1
                      border.color: block.loaded ? Commons.Color.accent : root.dim
                    }
                    Text {
                      textFormat: Text.PlainText
                      id: runtimeName
                      anchors.left: dot.right
                      anchors.leftMargin: Style.space(8)
                      text: block.modelData.name
                      color: root.fg
                      font.family: root.font
                      font.pixelSize: Style.font.body
                      font.bold: block.loaded
                    }
                    Text {
                      textFormat: Text.PlainText
                      anchors.right: parent.right
                      anchors.verticalCenter: parent.verticalCenter
                      text: root.runtimeState(block.modelData)
                      color: block.loaded ? Commons.Color.accent : root.dim
                      font.family: root.font
                      font.pixelSize: Style.font.caption
                    }
                  }

                  Repeater {
                    model: block.modelData.models
                    delegate: Column {
                      id: modelBlock
                      required property var modelData
                      readonly property bool hasUsage: modelData.context_used !== undefined && modelData.context_used !== null && modelData.context > 0
                      width: block.width
                      spacing: Style.space(3)
                      Text {
                        textFormat: Text.PlainText
                        width: parent.width
                        leftPadding: Style.space(16)
                        elide: Text.ElideMiddle
                        text: "󰗚 " + modelBlock.modelData.name
                          + (modelBlock.modelData.context && !modelBlock.hasUsage ? "  ·  " + root.ctx(modelBlock.modelData.context) : "")
                          + (modelBlock.modelData.state && modelBlock.modelData.state !== "loaded" ? "  ·  " + root.stateName(modelBlock.modelData.state) : "")
                        color: root.fg
                        font.family: root.font
                        font.pixelSize: Style.font.caption
                      }
                      // Tokens in the context window.
                      Item {
                        visible: modelBlock.hasUsage
                        x: Style.space(16)
                        width: parent.width - x
                        height: visible ? Math.max(contextLabel.height, contextValue.height) + Style.space(8) : 0
                        readonly property real fraction: modelBlock.hasUsage ? modelBlock.modelData.context_used / modelBlock.modelData.context : 0
                        Text {
                          textFormat: Text.PlainText
                          id: contextLabel
                          text: root.t("context")
                          color: root.dim
                          font.family: root.font
                          font.pixelSize: Style.font.caption
                        }
                        Text {
                          textFormat: Text.PlainText
                          id: contextValue
                          anchors.right: parent.right
                          text: root.t("tokensPct", [root.tokens(modelBlock.modelData.context_used), root.tokens(modelBlock.modelData.context), Math.round(parent.fraction * 100)])
                          color: parent.fraction >= 0.9 ? root.levelColor(parent.fraction) : root.fg
                          font.family: root.font
                          font.pixelSize: Style.font.caption
                        }
                        Rectangle {
                          anchors.bottom: parent.bottom
                          width: parent.width
                          height: Style.space(4)
                          radius: Math.min(root.corners.small, height / 2)
                          color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.12)
                          Rectangle {
                            width: parent.width * Math.max(0, Math.min(1, parent.parent.fraction))
                            height: parent.height
                            radius: parent.radius
                            color: root.levelColor(parent.parent.fraction)
                            Behavior on width { NumberAnimation { duration: 400; easing.type: Easing.OutCubic } }
                          }
                        }
                      }
                    }
                  }

                  Text {
                    textFormat: Text.PlainText
                    visible: block.modelData.running
                    width: block.width
                    leftPadding: Style.space(16)
                    wrapMode: Text.WordWrap
                    text: root.t("rtVram", [root.gib(block.modelData.vram)])
                      + ((block.modelData.spilled || 0) > 268435456 ? " " + root.t("rtInRam", [root.gib(block.modelData.spilled)]) : "")
                      + "  ·  CPU " + root.pct(block.modelData.cpu)
                      + "  ·  " + root.t("rtRam", [root.gib(block.modelData.memory)])
                      + (block.modelData.clients.length ? "  ·  " + root.t("usedBy", [block.modelData.clients.join(", ")]) : "")
                    color: root.dim
                    font.family: root.font
                    font.pixelSize: Style.font.caption
                  }
                }
              }

              PanelSeparator { width: parent.width; foreground: root.fg }

              Row {
                spacing: Style.space(8)
                Button {
                  text: root.t("freeGpu")
                  iconText: "󰆴"
                  bordered: true
                  radius: root.corners.control
                  foreground: root.fg
                  fontFamily: root.font
                  enabled: root.stats.active === true
                  tooltipText: root.t("freeGpuTip")
                  onClicked: Quickshell.execDetached(["bash", root.hostWidget.scriptDir + "/free-gpu.sh"])
                }
                Button {
                  text: "btop"
                  iconText: "󰍛"
                  bordered: true
                  radius: root.corners.control
                  foreground: root.fg
                  fontFamily: root.font
                  onClicked: { root.close(); if (root.bar) root.bar.run("omarchy-launch-or-focus-tui btop") }
                }
              }
            }
          }
        }
      }
    }
  }
}
