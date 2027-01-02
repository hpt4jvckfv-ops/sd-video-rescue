import Cocoa
import Darwin
import QuartzCore
import WebKit
import UserNotifications

func writeStandardError(_ message: String) {
    if let data = message.data(using: .utf8) {
        FileHandle.standardError.write(data)
    }
}

@main
struct SDVideoRescueMain {
    private static var retainedDelegate: AppDelegate?

    static func main() {
        if CommandLine.arguments.contains("--backend-only") {
            runBackendOnly()
        }
        let application = NSApplication.shared
        let delegate = AppDelegate()
        retainedDelegate = delegate
        application.delegate = delegate
        application.setActivationPolicy(.regular)
        application.run()
    }

    static func bundlePaths() -> (macos: URL, resources: URL, backend: URL) {
        let executable = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        let macos = executable.deletingLastPathComponent()
        let resources = macos
            .deletingLastPathComponent()
            .appendingPathComponent("Resources", isDirectory: true)
        let backend = resources
            .appendingPathComponent("backend", isDirectory: true)
            .appendingPathComponent("SDVRBackend")
        return (macos, resources, backend)
    }

    private static func runBackendOnly() -> Never {
        let paths = bundlePaths()
        guard FileManager.default.isExecutableFile(atPath: paths.backend.path) else {
            writeStandardError("Bundled backend was not found: \(paths.backend.path)\n")
            exit(127)
        }
        setenv("SDVR_BUNDLED_BIN", paths.macos.path, 1)
        setenv(
            "SDVR_VISION_HELPER",
            paths.macos.appendingPathComponent("vision_helper").path,
            1
        )
        setenv("SDVR_NO_BROWSER", "1", 1)

        let forwarded = CommandLine.arguments
            .dropFirst()
            .filter { $0 != "--backend-only" }
        let arguments = [paths.backend.path] + Array(forwarded)
        var cArguments: [UnsafeMutablePointer<CChar>?] = arguments.map { strdup($0) } + [nil]
        paths.backend.path.withCString { backendPath in
            cArguments.withUnsafeBufferPointer { buffer in
                _ = execv(backendPath, buffer.baseAddress!)
            }
        }
        writeStandardError("Could not launch bundled backend with execv.\n")
        exit(127)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    private var window: NSWindow!
    private var rootEffect: NSVisualEffectView!
    private var webView: WKWebView?
    private var backend: Process?
    private var logHandle: FileHandle?
    private var logURL: URL?
    private var readyFile: URL?
    private var readyTimer: Timer?
    private var readyAttempts = 0
    private var isTerminating = false
    private var reportWindows: [NSWindow] = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        setUpMainMenu()
        createWindow()
        requestNotificationPermission()
        startBackend()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window?.makeKeyAndOrderFront(nil)
        }
        return true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        isTerminating = true
        stopBackend()
        return .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopBackend()
    }

    private func setUpMainMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "SD Video Rescue 정보",
            action: Selector(("orderFrontStandardAboutPanel:")),
            keyEquivalent: ""
        )
        appMenu.addItem(.separator())
        appMenu.addItem(
            withTitle: "SD Video Rescue 숨기기",
            action: Selector(("hide:")),
            keyEquivalent: "h"
        )
        let hideOthers = appMenu.addItem(
            withTitle: "기타 숨기기",
            action: Selector(("hideOtherApplications:")),
            keyEquivalent: "h"
        )
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(
            withTitle: "모두 보기",
            action: Selector(("unhideAllApplications:")),
            keyEquivalent: ""
        )
        appMenu.addItem(.separator())
        appMenu.addItem(
            withTitle: "SD Video Rescue 종료",
            action: Selector(("terminate:")),
            keyEquivalent: "q"
        )
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "편집")
        editMenu.addItem(withTitle: "실행 취소", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "실행 복귀", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "오려두기", action: Selector(("cut:")), keyEquivalent: "x")
        editMenu.addItem(withTitle: "복사하기", action: Selector(("copy:")), keyEquivalent: "c")
        editMenu.addItem(withTitle: "붙여넣기", action: Selector(("paste:")), keyEquivalent: "v")
        editMenu.addItem(withTitle: "모두 선택", action: Selector(("selectAll:")), keyEquivalent: "a")
        editItem.submenu = editMenu

        let windowItem = NSMenuItem()
        mainMenu.addItem(windowItem)
        let windowMenu = NSMenu(title: "윈도우")
        windowMenu.addItem(withTitle: "최소화", action: Selector(("performMiniaturize:")), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "확대/축소", action: Selector(("performZoom:")), keyEquivalent: "")
        windowMenu.addItem(.separator())
        windowMenu.addItem(withTitle: "모두 앞으로 가져오기", action: Selector(("arrangeInFront:")), keyEquivalent: "")
        windowItem.submenu = windowMenu

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    private func createWindow() {
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1180, height: 800),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "SD Video Rescue"
        window.minSize = NSSize(width: 980, height: 680)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.titlebarSeparatorStyle = .none
        window.center()
        window.setFrameAutosaveName("SDVideoRescueMainWindow")

        let background = NSVisualEffectView(
            frame: NSRect(origin: .zero, size: window.contentLayoutRect.size)
        )
        background.material = .underWindowBackground
        background.blendingMode = .behindWindow
        background.state = .active
        background.autoresizingMask = [.width, .height]
        rootEffect = background
        window.contentView = background

        setWindowContent(makeLoadingView("복구 엔진을 시작하는 중…"))
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func setWindowContent(_ view: NSView) {
        rootEffect.subviews.forEach { $0.removeFromSuperview() }
        view.translatesAutoresizingMaskIntoConstraints = false
        rootEffect.addSubview(view)
        NSLayoutConstraint.activate([
            view.leadingAnchor.constraint(equalTo: rootEffect.leadingAnchor),
            view.trailingAnchor.constraint(equalTo: rootEffect.trailingAnchor),
            view.topAnchor.constraint(equalTo: rootEffect.topAnchor),
            view.bottomAnchor.constraint(equalTo: rootEffect.bottomAnchor),
        ])
    }

    private func makeLoadingView(_ message: String) -> NSView {
        let container = NSView()
        container.wantsLayer = true

        let card = NSVisualEffectView()
        card.material = .popover
        card.blendingMode = .withinWindow
        card.state = .active
        card.wantsLayer = true
        card.layer?.cornerRadius = 26
        card.layer?.masksToBounds = true
        card.layer?.borderWidth = 1
        card.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.28).cgColor
        card.translatesAutoresizingMaskIntoConstraints = false

        let spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .large
        spinner.translatesAutoresizingMaskIntoConstraints = false
        spinner.startAnimation(nil)

        let title = NSTextField(labelWithString: "SD Video Rescue")
        title.font = NSFont.systemFont(ofSize: 26, weight: .semibold)
        title.alignment = .center
        let subtitle = NSTextField(labelWithString: message)
        subtitle.textColor = .secondaryLabelColor
        subtitle.alignment = .center

        let stack = NSStackView(views: [spinner, title, subtitle])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false

        card.addSubview(stack)
        container.addSubview(card)
        NSLayoutConstraint.activate([
            card.centerXAnchor.constraint(equalTo: container.centerXAnchor),
            card.centerYAnchor.constraint(equalTo: container.centerYAnchor),
            card.widthAnchor.constraint(greaterThanOrEqualToConstant: 380),
            stack.topAnchor.constraint(equalTo: card.topAnchor, constant: 34),
            stack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: -34),
            stack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 44),
            stack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -44),
        ])
        return container
    }

    private func requestNotificationPermission() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    private func startBackend() {
        readyTimer?.invalidate()
        readyTimer = nil
        readyAttempts = 0
        currentWebViewCleanup()
        setWindowContent(makeLoadingView("복구 엔진을 시작하는 중…"))

        let paths = SDVideoRescueMain.bundlePaths()
        guard FileManager.default.isExecutableFile(atPath: paths.backend.path) else {
            handleEngineFailure("앱에 포함된 복구 엔진을 찾지 못했습니다.\n\(paths.backend.path)")
            return
        }

        let ready = FileManager.default.temporaryDirectory
            .appendingPathComponent("sdvr-ready-\(getpid())-\(UUID().uuidString).json")
        readyFile = ready
        try? FileManager.default.removeItem(at: ready)

        do {
            let handle = try openBackendLog()
            let process = Process()
            process.executableURL = paths.backend
            process.currentDirectoryURL = paths.resources
                .appendingPathComponent("backend", isDirectory: true)
            process.standardOutput = handle
            process.standardError = handle

            var environment = ProcessInfo.processInfo.environment
            environment["SDVR_NO_BROWSER"] = "1"
            environment["SDVR_PORT"] = "0"
            environment["SDVR_READY_FILE"] = ready.path
            environment["SDVR_PARENT_PID"] = String(getpid())
            environment["SDVR_BUNDLED_BIN"] = paths.macos.path
            environment["SDVR_VISION_HELPER"] = paths.macos
                .appendingPathComponent("vision_helper").path
            environment["PYTHONUNBUFFERED"] = "1"
            process.environment = environment

            process.terminationHandler = { [weak self] finished in
                DispatchQueue.main.async {
                    guard let self = self, !self.isTerminating else { return }
                    guard self.backend === finished else { return }
                    let status = finished.terminationStatus
                    self.backend = nil
                    self.handleEngineFailure("복구 엔진이 종료되었습니다. (종료 코드 \(status))")
                }
            }
            try process.run()
            backend = process
        } catch {
            handleEngineFailure("복구 엔진을 시작하지 못했습니다.\n\(error.localizedDescription)")
            return
        }

        readyTimer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] _ in
            self?.pollReadyFile()
        }
    }

    private func openBackendLog() throws -> FileHandle {
        let library = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
        let directory = library.appendingPathComponent("Logs/SDVideoRescue", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent("backend.log")
        if !FileManager.default.fileExists(atPath: url.path) {
            FileManager.default.createFile(atPath: url.path, contents: nil)
        }
        let handle = try FileHandle(forWritingTo: url)
        _ = try? handle.seekToEnd()
        logHandle = handle
        logURL = url
        return handle
    }

    private func pollReadyFile() {
        readyAttempts += 1
        guard let ready = readyFile else { return }
        if let data = try? Data(contentsOf: ready),
           let object = try? JSONSerialization.jsonObject(with: data),
           let payload = object as? [String: Any],
           let urlString = payload["url"] as? String,
           let url = URL(string: urlString) {
            readyTimer?.invalidate()
            readyTimer = nil
            loadWebUI(url)
            return
        }
        if readyAttempts > 400 {
            readyTimer?.invalidate()
            readyTimer = nil
            handleEngineFailure("복구 엔진이 60초 안에 준비되지 않았습니다.")
        }
    }

    private func loadWebUI(_ url: URL) {
        currentWebViewCleanup()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        configuration.userContentController.addUserScript(
            WKUserScript(
                source: "document.documentElement.classList.add('native-app');",
                injectionTime: .atDocumentStart,
                forMainFrameOnly: true
            )
        )
        configuration.userContentController.add(self, name: "sdvr")

        let view = WKWebView(frame: .zero, configuration: configuration)
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsBackForwardNavigationGestures = false
        view.autoresizingMask = [.width, .height]
        view.setValue(false, forKey: "drawsBackground")
        view.underPageBackgroundColor = .clear
        view.scrollView.drawsBackground = false
        webView = view
        setWindowContent(view)
        view.load(URLRequest(url: url))
    }

    private func currentWebViewCleanup() {
        if let view = webView {
            view.configuration.userContentController.removeScriptMessageHandler(forName: "sdvr")
            view.navigationDelegate = nil
            view.uiDelegate = nil
            view.removeFromSuperview()
        }
        webView = nil
    }

    private func stopBackend() {
        readyTimer?.invalidate()
        readyTimer = nil
        if let process = backend {
            backend = nil
            if process.isRunning {
                process.terminate()
            }
        }
        logHandle?.closeFile()
        logHandle = nil
        if let ready = readyFile {
            try? FileManager.default.removeItem(at: ready)
        }
        readyFile = nil
    }

    private func handleEngineFailure(_ detail: String) {
        guard !isTerminating else { return }
        readyTimer?.invalidate()
        readyTimer = nil
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "복구 엔진에 문제가 발생했습니다"
        var text = detail
        if let log = logURL {
            text += "\n\n로그: \(log.path)"
        }
        alert.informativeText = text
        alert.addButton(withTitle: "다시 시작")
        alert.addButton(withTitle: "종료")
        let response = alert.runModal()
        if response == .alertFirstButtonReturn {
            stopBackend()
            startBackend()
        } else {
            NSApp.terminate(nil)
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "sdvr",
              let body = message.body as? [String: Any],
              let action = body["action"] as? String else {
            return
        }
        switch action {
        case "pickFolder":
            presentFolderPicker(body)
        case "openFolder":
            if let path = body["path"] as? String {
                openFolder(path)
            }
        case "notify":
            sendNotification(
                title: body["title"] as? String ?? "SD Video Rescue",
                detail: body["body"] as? String ?? ""
            )
        case "progress":
            updateDockProgress(body["value"])
        default:
            break
        }
    }

    private func presentFolderPicker(_ body: [String: Any]) {
        guard let identifier = body["id"] as? String else { return }
        let purpose = body["purpose"] as? String ?? "image"
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        if purpose == "image" {
            panel.message = "카드 이미지와 분석 결과를 저장할 폴더를 선택하세요"
            panel.prompt = "이 폴더 선택"
        } else {
            panel.message = "복구 파일을 저장할 폴더를 선택하세요"
            panel.prompt = "복구 폴더 선택"
        }
        if let raw = body["defaultPath"] as? String, !raw.isEmpty {
            var url = URL(fileURLWithPath: raw, isDirectory: true)
            var isDirectory: ObjCBool = false
            while !FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory),
                  url.path != "/" {
                url.deleteLastPathComponent()
            }
            if FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory) {
                panel.directoryURL = isDirectory.boolValue ? url : url.deletingLastPathComponent()
            }
        }
        panel.beginSheetModal(for: window) { [weak self] response in
            guard let self = self else { return }
            if response == .OK, let url = panel.url {
                self.resolveFolderPicker(["id": identifier, "path": url.path])
            } else {
                self.resolveFolderPicker(["id": identifier, "cancelled": true])
            }
        }
    }

    private func resolveFolderPicker(_ payload: [String: Any]) {
        guard JSONSerialization.isValidJSONObject(payload),
              let data = try? JSONSerialization.data(withJSONObject: payload),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        webView?.evaluateJavaScript(
            "window.sdvrBridge && window.sdvrBridge._resolve(\(json));",
            completionHandler: nil
        )
    }

    private func openFolder(_ path: String) {
        var isDirectory: ObjCBool = false
        guard !path.isEmpty,
              FileManager.default.fileExists(atPath: path, isDirectory: &isDirectory),
              isDirectory.boolValue else {
            return
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: path, isDirectory: true))
    }

    private func sendNotification(title: String, detail: String) {
        if !NSApp.isActive {
            NSApp.requestUserAttention(.informationalRequest)
        }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = detail
        content.sound = .default
        let request = UNNotificationRequest(
            identifier: UUID().uuidString,
            content: content,
            trigger: nil
        )
        UNUserNotificationCenter.current().add(request, withCompletionHandler: nil)
    }

    private func updateDockProgress(_ value: Any?) {
        if let number = value as? NSNumber {
            let percent = max(0, min(100, number.intValue))
            NSApp.dockTile.badgeLabel = "\(percent)%"
        } else {
            NSApp.dockTile.badgeLabel = nil
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        window.title = "SD Video Rescue"
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        if isLocalReport(url) {
            if url.path == "/api/report" && queryValue(url, "format") == "csv" {
                NSWorkspace.shared.open(url)
            } else {
                openReportWindow(url)
            }
            decisionHandler(.cancel)
            return
        }
        if navigationAction.navigationType == .linkActivated,
           let scheme = url.scheme?.lowercased(),
           ["http", "https"].contains(scheme) {
            let host = url.host?.lowercased() ?? ""
            if host != "127.0.0.1" && host != "localhost" {
                NSWorkspace.shared.open(url)
                decisionHandler(.cancel)
                return
            }
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = navigationAction.request.url, isLocalReport(url) {
            openReportWindow(url)
        } else if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    private func isLocalReport(_ url: URL) -> Bool {
        (url.host == "127.0.0.1" || url.host == "localhost")
            && url.path == "/api/report"
    }

    private func queryValue(_ url: URL, _ key: String) -> String? {
        URLComponents(url: url, resolvingAgainstBaseURL: false)?
            .queryItems?
            .first(where: { $0.name == key })?
            .value
    }

    private func openReportWindow(_ url: URL) {
        let reportWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1040, height: 760),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        reportWindow.title = "SD Video Rescue 포렌식 리포트"
        reportWindow.isReleasedWhenClosed = false
        reportWindow.center()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let view = WKWebView(frame: .zero, configuration: configuration)
        view.navigationDelegate = self
        view.autoresizingMask = [.width, .height]
        reportWindow.contentView = view
        reportWindows.append(reportWindow)
        reportWindow.makeKeyAndOrderFront(nil)
        view.load(URLRequest(url: url))
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code != NSURLErrorCancelled {
            handleEngineFailure("화면을 불러오지 못했습니다.\n\(error.localizedDescription)")
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code != NSURLErrorCancelled {
            handleEngineFailure("복구 엔진 화면에 연결하지 못했습니다.\n\(error.localizedDescription)")
        }
    }
}
