import AppKit
import Darwin
import UniformTypeIdentifiers

private struct ScanReport: Equatable {
    var completed = 0
    var total: Int?
    var lastOrigin = ""
    var lastMaps = 0
    var lastPages = 0
    var finalSummary = ""
    var result: URL?
    var problem = ""
}

// Keep the byte buffer bounded and decode UTF-8 only after a complete line arrives.
private func drain(_ handle: FileHandle, receive: (String) -> Void) {
    defer { try? handle.close() }
    var line = Data()
    var tooLong = false
    func finishLine() {
        if !tooLong, !line.isEmpty, var text = String(data: line, encoding: .utf8) {
            if text.last == "\r" { text.removeLast() }
            receive(text)
        }
        line.removeAll(keepingCapacity: true)
        tooLong = false
    }
    while true {
        let chunk = handle.availableData
        if chunk.isEmpty { finishLine(); return }
        var start = chunk.startIndex
        while start < chunk.endIndex {
            let end = chunk[start...].firstIndex(of: 10) ?? chunk.endIndex
            if line.count + (end - start) > 131_072 { tooLong = true }
            if !tooLong { line.append(contentsOf: chunk[start..<end]) }
            if end == chunk.endIndex { break }
            finishLine()
            start = end + 1
        }
    }
}

private final class ScanSession {
    private let process = Process()
    private let lock = NSLock()
    private var report = ScanReport()
    private var scratch: URL?
    private(set) var stopping = false
    let destination: URL

    init(destination: URL) { self.destination = destination }

    func snapshot() -> ScanReport {
        lock.lock()
        defer { lock.unlock() }
        return report
    }

    private func accept(_ line: String, fromError: Bool, privateProxy: Bool) {
        lock.lock()
        defer { lock.unlock() }
        if !fromError {
            // Older helpers also print a human-readable final summary on stdout.
            if report.finalSummary.isEmpty, line.contains(" domain diperiksa, "), line.hasSuffix("URL halaman unik.") {
                report.finalSummary = String(line.prefix(300))
            }
            return
        }
        let fields = line.split(separator: "\t", maxSplits: 5, omittingEmptySubsequences: false)
        switch fields.first {
        case "SITEMAP_PROGRESS":
            guard fields.count == 6, let done = Int(fields[1]), let total = Int(fields[2]),
                  let maps = Int(fields[3]), let pages = Int(fields[4]), done >= 0, total >= done,
                  maps >= 0, pages >= 0 else { return }
            report.completed = done
            report.total = total
            report.lastMaps = maps
            report.lastPages = pages
            report.lastOrigin = String(fields[5])
        case "SITEMAP_TOTAL":
            guard fields.count == 4, let domains = Int(fields[1]), let maps = Int(fields[2]),
                  let pages = Int(fields[3]), domains >= 0, maps >= 0, pages >= 0 else { return }
            report.finalSummary = "\(domains) domain diperiksa · \(maps) sitemap · \(pages) URL halaman unik"
        case "SITEMAP_RESULT":
            guard fields.count == 2, let result = URL(string: String(fields[1])), result.isFileURL,
                  result.path.hasPrefix("/"),
                  result.deletingLastPathComponent().resolvingSymlinksInPath().standardizedFileURL.path ==
                    destination.resolvingSymlinksInPath().standardizedFileURL.path else { return }
            report.result = result
        default:
            if !line.isEmpty, !privateProxy { report.problem = String(line.prefix(300)) }
        }
    }

    func start(helper: URL, typed: String?, file: URL?, workers: String, proxy: String,
               ignoreRobots: Bool, finished: @escaping (Int32) -> Void) throws {
        let input: URL
        if let file = file {
            input = file
        } else {
            let temp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
            try FileManager.default.createDirectory(at: temp, withIntermediateDirectories: false,
                                                    attributes: [.posixPermissions: 0o700])
            scratch = temp
            input = temp.appendingPathComponent("domain.txt")
            try (typed ?? "").write(to: input, atomically: true, encoding: .utf8)
        }
        let output = Pipe(), errors = Pipe()
        process.executableURL = helper
        process.arguments = ["--file", input.path, "--output", destination.path, "--workers", workers]
        if ignoreRobots {
            process.arguments?.append("--ignore-robots")
        }
        var env = ProcessInfo.processInfo.environment
        env["SITEMAP_BOT_GUI"] = "1"
        if !proxy.isEmpty {
            // curl's lowercase variables take precedence over inherited uppercase variants.
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
        }
        process.environment = env
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = output
        process.standardError = errors
        try process.run()
        let readers = DispatchGroup()
        let privateProxy = !proxy.isEmpty
        for (pipe, fromError) in [(output, false), (errors, true)] {
            DispatchQueue.global(qos: .utility).async(group: readers) {
                drain(pipe.fileHandleForReading) { self.accept($0, fromError: fromError, privateProxy: privateProxy) }
            }
        }
        DispatchQueue.global(qos: .utility).async {
            self.process.waitUntilExit()
            readers.wait()
            let code = self.process.terminationStatus
            DispatchQueue.main.async { finished(code) }
        }
    }

    func stop() {
        guard !stopping else { return }
        stopping = true
        signal(SIGINT)
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) { [weak self] in self?.signal(SIGTERM) }
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in self?.signal(SIGKILL) }
    }

    func signal(_ value: Int32) {
        if process.isRunning { _ = Darwin.kill(process.processIdentifier, value) }
    }

    deinit { if let dir = scratch { try? FileManager.default.removeItem(at: dir) } }
}

private func label(_ text: String, size: CGFloat = 13, weight: NSFont.Weight = .regular,
                   color: NSColor = .labelColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.lineBreakMode = .byTruncatingTail
    return field
}

private func stack(_ views: [NSView], _ orientation: NSUserInterfaceLayoutOrientation, spacing: CGFloat) -> NSStackView {
    let result = NSStackView(views: views)
    result.orientation = orientation
    result.spacing = spacing
    result.alignment = orientation == .vertical ? .leading : .centerY
    return result
}

private func spacer() -> NSView {
    let view = NSView()
    view.setContentHuggingPriority(.defaultLow, for: .horizontal)
    return view
}

private final class AppController: NSObject, NSApplicationDelegate, NSWindowDelegate, NSTextViewDelegate {
    private var window: NSWindow!
    private let mode = NSSegmentedControl(labels: ["Ketik domain", "Berkas teks"], trackingMode: .selectOne, target: nil, action: nil)
    private let scroll = NSTextView.scrollableTextView()
    private var editor: NSTextView { scroll.documentView as! NSTextView }
    private let fileName = label("Belum ada berkas yang dipilih", color: .secondaryLabelColor)
    private let outputName = label("")
    private let workers = NSPopUpButton(frame: .zero, pullsDown: false)
    private let proxy = NSSecureTextField()
    private let ignoreRobots = NSButton(checkboxWithTitle: "Abaikan robots.txt", target: nil, action: nil)
    private let chooseInput = NSButton()
    private let chooseOutput = NSButton()
    private let startButton = NSButton()
    private let stopButton = NSButton()
    private let folderButton = NSButton()
    private let mapsButton = NSButton()
    private let pagesButton = NSButton()
    private let errorsButton = NSButton()
    private let status = label("Siap", size: 15, weight: .semibold)
    private let detail = label("Masukkan daftar domain untuk memulai.", color: .secondaryLabelColor)
    private let progress = NSProgressIndicator()
    private var typedBox: NSView!
    private var fileBox: NSView!
    private var resultsRow: NSStackView!
    private var inputFile: URL?
    private var outputFolder = (FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first ??
                               FileManager.default.homeDirectoryForCurrentUser).appendingPathComponent("Hasil Sitemap", isDirectory: true)
    private var result: URL?
    private var session: ScanSession?
    private var ticker: Timer?
    private var lastReport: ScanReport?
    private var quitWhenDone = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        makeMenu()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 720, height: 625),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Sitemap Bot"
        window.contentMinSize = NSSize(width: 635, height: 570)
        window.isReleasedWhenClosed = false
        window.delegate = self
        makeForm()
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        window.makeFirstResponder(editor)
    }

    private func makeMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "Keluar dari Sitemap Bot", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let editItem = NSMenuItem()
        main.addItem(editItem)
        let edit = NSMenu(title: "Edit")
        editItem.submenu = edit
        for (name, selector, key) in [("Urungkan", "undo:", "z"), ("Potong", "cut:", "x"),
                                      ("Salin", "copy:", "c"), ("Tempel", "paste:", "v"), ("Pilih semua", "selectAll:", "a")] {
            edit.addItem(withTitle: name, action: NSSelectorFromString(selector), keyEquivalent: key)
        }
        let windowItem = NSMenuItem()
        main.addItem(windowItem)
        let menu = NSMenu(title: "Jendela")
        windowItem.submenu = menu
        menu.addItem(withTitle: "Minimalkan", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        menu.addItem(withTitle: "Tutup", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = menu
        NSApp.mainMenu = main
    }

    private func button(_ item: NSButton, _ title: String, _ action: Selector) {
        item.title = title
        item.target = self
        item.action = action
        item.bezelStyle = .rounded
        item.setContentCompressionResistancePriority(.required, for: .horizontal)
    }

    private func makeForm() {
        guard let root = window.contentView else { return }
        let content = NSStackView()
        content.orientation = .vertical
        content.alignment = .leading
        content.spacing = 15
        content.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(content)
        NSLayoutConstraint.activate([
            content.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 26),
            content.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -26),
            content.topAnchor.constraint(equalTo: root.topAnchor, constant: 22),
            content.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -20)
        ])
        func add(_ view: NSView, full: Bool = true) {
            content.addArrangedSubview(view)
            if full { view.widthAnchor.constraint(equalTo: content.widthAnchor).isActive = true }
        }

        add(label("Pemindaian sitemap", size: 25, weight: .semibold))
        mode.selectedSegment = 0
        mode.target = self
        mode.action = #selector(switchMode)
        mode.setAccessibilityLabel("Sumber daftar domain")
        add(stack([label("Daftar domain", size: 14, weight: .semibold), spacer(), mode], .horizontal, spacing: 8))

        scroll.borderType = .bezelBorder
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        editor.isRichText = false
        editor.allowsUndo = true
        editor.isAutomaticQuoteSubstitutionEnabled = false
        editor.isAutomaticDashSubstitutionEnabled = false
        editor.isAutomaticSpellingCorrectionEnabled = false
        editor.font = .monospacedSystemFont(ofSize: 13, weight: .regular)
        editor.textContainerInset = NSSize(width: 7, height: 7)
        editor.setAccessibilityLabel("Daftar domain, satu domain per baris")
        editor.delegate = self
        let hint = label("Satu domain per baris, misalnya example.com.", size: 12, color: .secondaryLabelColor)
        let typed = stack([scroll, hint], .vertical, spacing: 6)
        scroll.widthAnchor.constraint(equalTo: typed.widthAnchor).isActive = true
        typedBox = typed

        button(chooseInput, "Pilih berkas…", #selector(selectFile))
        fileName.lineBreakMode = .byTruncatingMiddle
        let fileLine = stack([chooseInput, fileName], .horizontal, spacing: 10)
        let file = stack([fileLine, label("Gunakan berkas .txt UTF-8 dengan satu domain per baris.", size: 12, color: .secondaryLabelColor), NSView()], .vertical, spacing: 10)
        fileLine.widthAnchor.constraint(lessThanOrEqualTo: file.widthAnchor).isActive = true
        fileBox = file
        let inputArea = NSView()
        add(inputArea)
        inputArea.heightAnchor.constraint(greaterThanOrEqualToConstant: 110).isActive = true
        for view in [typed, file] {
            view.translatesAutoresizingMaskIntoConstraints = false
            inputArea.addSubview(view)
            NSLayoutConstraint.activate([
                view.leadingAnchor.constraint(equalTo: inputArea.leadingAnchor),
                view.trailingAnchor.constraint(equalTo: inputArea.trailingAnchor),
                view.topAnchor.constraint(equalTo: inputArea.topAnchor), view.bottomAnchor.constraint(equalTo: inputArea.bottomAnchor)
            ])
        }
        file.isHidden = true

        func separator() {
            let line = NSBox()
            line.boxType = .separator
            add(line)
        }
        separator()
        button(chooseOutput, "Ubah…", #selector(selectOutput))
        outputName.lineBreakMode = .byTruncatingMiddle
        outputName.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        outputName.setContentHuggingPriority(.defaultLow, for: .horizontal)
        updateOutput()
        add(stack([label("Folder hasil", weight: .medium), outputName, chooseOutput], .horizontal, spacing: 12))
        workers.addItems(withTitles: ["1", "2", "4", "8", "16", "32"])
        workers.selectItem(withTitle: "4")
        workers.setAccessibilityLabel("Jumlah domain yang diperiksa bersamaan")
        workers.toolTip = "Jumlah domain yang diperiksa bersamaan"
        proxy.placeholderString = "http://host:port"
        proxy.toolTip = "Alamat proxy opsional, termasuk port dan kredensial jika diperlukan."
        proxy.setAccessibilityLabel("Proxy opsional")
        proxy.widthAnchor.constraint(greaterThanOrEqualToConstant: 130).isActive = true
        proxy.setContentHuggingPriority(.defaultLow, for: .horizontal)
        ignoreRobots.toolTip = "Tetap ambil sitemap meskipun robots.txt melarang. Deklarasi Sitemap dan Crawl-delay tetap dipakai."
        ignoreRobots.setAccessibilityLabel("Abaikan aturan robots.txt")
        add(stack([label("Domain paralel", weight: .medium), workers, label("Proxy (opsional)", weight: .medium), proxy], .horizontal, spacing: 12))
        add(ignoreRobots)
        separator()

        button(startButton, "Mulai pemindaian", #selector(startRun))
        startButton.keyEquivalent = "\r"
        startButton.keyEquivalentModifierMask = [.command]
        startButton.toolTip = "Mulai pemindaian (⌘↩)"
        startButton.bezelColor = .controlAccentColor
        button(stopButton, "Hentikan", #selector(stopRun))
        stopButton.keyEquivalent = "."
        stopButton.keyEquivalentModifierMask = [.command]
        add(stack([status, spacer(), stopButton, startButton], .horizontal, spacing: 8))
        progress.style = .bar
        progress.controlSize = .small
        progress.isIndeterminate = false
        progress.minValue = 0
        progress.maxValue = 1
        progress.setAccessibilityLabel("Progres pemindaian")
        add(progress)
        detail.maximumNumberOfLines = 2
        detail.lineBreakMode = .byWordWrapping
        add(detail)
        button(mapsButton, "Buka sitemap", #selector(openMaps))
        button(pagesButton, "Buka daftar URL", #selector(openPages))
        button(errorsButton, "Lihat kesalahan", #selector(openErrors))
        errorsButton.isHidden = true
        button(folderButton, "Buka folder hasil", #selector(openFolder))
        resultsRow = stack([mapsButton, pagesButton, errorsButton, spacer(), folderButton], .horizontal, spacing: 8)
        add(resultsRow)
        refreshControls()
    }

    private func updateOutput() {
        outputName.stringValue = (outputFolder.path as NSString).abbreviatingWithTildeInPath
        outputName.toolTip = outputFolder.path
    }

    func textDidChange(_ notification: Notification) { refreshControls() }

    @objc private func switchMode() {
        typedBox.isHidden = mode.selectedSegment != 0
        fileBox.isHidden = mode.selectedSegment == 0
        refreshControls()
        window.makeFirstResponder(mode.selectedSegment == 0 ? editor : chooseInput)
    }

    @objc private func selectFile() {
        let panel = NSOpenPanel()
        panel.title = "Pilih daftar domain"
        panel.allowedContentTypes = [.plainText]
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.beginSheetModal(for: window) { [weak self] response in
            guard let self = self, response == .OK, let url = panel.url else { return }
            self.inputFile = url
            self.fileName.stringValue = url.lastPathComponent
            self.fileName.toolTip = url.path
            self.refreshControls()
        }
    }

    @objc private func selectOutput() {
        let panel = NSOpenPanel()
        panel.title = "Pilih folder hasil"
        panel.prompt = "Pilih folder"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.directoryURL = FileManager.default.fileExists(atPath: outputFolder.path) ? outputFolder : outputFolder.deletingLastPathComponent()
        panel.beginSheetModal(for: window) { [weak self] response in
            guard let self = self, response == .OK, let url = panel.url else { return }
            self.outputFolder = url
            self.updateOutput()
        }
    }

    private func refreshControls() {
        let idle = session == nil
        mode.isEnabled = idle
        editor.isEditable = idle
        workers.isEnabled = idle
        proxy.isEnabled = idle
        ignoreRobots.isEnabled = idle
        chooseInput.isEnabled = idle
        chooseOutput.isEnabled = idle
        startButton.isEnabled = idle && (mode.selectedSegment == 0 ? (editor.textStorage?.length ?? 0) > 0 : inputFile != nil)
        stopButton.isEnabled = !idle && session?.stopping == false
        for button in [mapsButton, pagesButton, errorsButton, folderButton] { button.isEnabled = idle && result != nil }
    }

    private func inform(_ title: String, _ message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "Tutup")
        alert.beginSheetModal(for: window)
    }

    @objc private func startRun() {
        guard session == nil else { return }
        guard let helper = Bundle.main.url(forResource: "sitemap-bot", withExtension: nil),
              FileManager.default.isExecutableFile(atPath: helper.path) else {
            inform("Mesin pemindaian tidak tersedia", "Pasang kembali aplikasi lengkap beserta mesin Sitemap Bot.")
            return
        }
        let typed = mode.selectedSegment == 0 ? editor.string : nil
        let file = mode.selectedSegment == 1 ? inputFile : nil
        if let text = typed {
            guard text.components(separatedBy: .newlines).contains(where: {
                let line = $0.trimmingCharacters(in: .whitespaces)
                return !line.isEmpty && !line.hasPrefix("#")
            }) else { inform("Daftar domain kosong", "Masukkan setidaknya satu domain."); return }
        } else if file == nil || !FileManager.default.isReadableFile(atPath: file!.path) {
            inform("Berkas tidak dapat dibaca", "Pilih kembali berkas daftar domain yang dapat diakses.")
            return
        }
        let proxyValue = proxy.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        if !proxyValue.isEmpty {
            guard let value = URLComponents(string: proxyValue),
                  ["http", "https", "socks4", "socks4a", "socks5", "socks5h"].contains(value.scheme?.lowercased() ?? ""),
                  value.host?.isEmpty == false, value.query == nil, value.fragment == nil,
                  value.path.isEmpty || value.path == "/" else {
                inform("Alamat proxy tidak valid", "Gunakan alamat lengkap seperti http://host:8080 atau socks5://host:1080.")
                return
            }
        }
        let active = ScanSession(destination: outputFolder)
        do {
            try active.start(helper: helper, typed: typed, file: file, workers: workers.titleOfSelectedItem ?? "4",
                             proxy: proxyValue, ignoreRobots: ignoreRobots.state == .on) { [weak self, weak active] code in
                guard let self = self, let active = active else { return }
                self.finished(active, code: code)
            }
        } catch {
            inform("Pemindaian gagal dimulai", error.localizedDescription)
            return
        }
        session = active
        result = nil
        lastReport = nil
        errorsButton.isHidden = true
        status.stringValue = "Memindai…"
        detail.stringValue = "Membaca daftar domain."
        progress.isIndeterminate = true
        progress.startAnimation(nil)
        refreshControls()
        let timer = Timer(timeInterval: 0.15, repeats: true) { [weak self] _ in self?.showProgress() }
        ticker = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    private func showProgress() {
        guard let active = session, !active.stopping else { return }
        let report = active.snapshot()
        guard report != lastReport, let total = report.total else { return }
        lastReport = report
        progress.stopAnimation(nil)
        progress.isIndeterminate = false
        progress.maxValue = Double(max(1, total))
        progress.doubleValue = Double(report.completed)
        status.stringValue = "\(report.completed) dari \(total) domain"
        if !report.lastOrigin.isEmpty {
            detail.stringValue = "\(report.lastOrigin) · \(report.lastMaps) sitemap · \(report.lastPages) URL"
        } else {
            detail.stringValue = total > 0 ? "Mengambil sitemap." : "Memeriksa daftar domain."
        }
    }

    @objc private func stopRun() {
        session?.stop()
        status.stringValue = "Menghentikan…"
        detail.stringValue = "Menunggu mesin pemindaian selesai."
        refreshControls()
    }

    private func finished(_ active: ScanSession, code: Int32) {
        guard session === active else { return }
        let report = active.snapshot()
        ticker?.invalidate()
        ticker = nil
        progress.stopAnimation(nil)
        progress.isIndeterminate = false
        progress.maxValue = Double(max(1, report.total ?? 1))
        progress.doubleValue = Double(report.completed)
        result = report.result
        let stopped = active.stopping || code == 130
        if stopped {
            status.stringValue = "Dihentikan"
            detail.stringValue = "\(report.completed) domain selesai diperiksa."
        } else {
            status.stringValue = code == 0 ? "Selesai" : (code == 2 && result != nil ? "Selesai sebagian" : "Pemindaian gagal")
            if !report.finalSummary.isEmpty { detail.stringValue = report.finalSummary }
            else if !report.problem.isEmpty { detail.stringValue = report.problem }
            else { detail.stringValue = "Mesin pemindaian berakhir dengan kode \(code)." }
        }
        errorsButton.isHidden = code == 0 || result == nil
        session = nil
        refreshControls()
        if quitWhenDone { NSApp.reply(toApplicationShouldTerminate: true) }
    }

    private func openResult(_ name: String?) {
        guard let dir = result else { return }
        let url = name.map { dir.appendingPathComponent($0) } ?? dir
        guard FileManager.default.fileExists(atPath: url.path), NSWorkspace.shared.open(url) else {
            inform("Hasil tidak dapat dibuka", "Periksa kembali lokasi hasil di \(dir.path).")
            return
        }
    }
    @objc private func openMaps() { openResult("sitemaps.txt") }
    @objc private func openPages() { openResult("urls.txt") }
    @objc private func openErrors() { openResult("errors.txt") }
    @objc private func openFolder() { openResult(nil) }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if session != nil { NSApp.terminate(nil); return false }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard session != nil else { return .terminateNow }
        if quitWhenDone { return .terminateLater }
        if session?.stopping == false {
            let alert = NSAlert()
            alert.messageText = "Hentikan pemindaian sebelum keluar?"
            alert.informativeText = "Pemindaian sedang berjalan. Anda dapat menunggu hingga hasilnya tersedia."
            alert.addButton(withTitle: "Lanjutkan pemindaian")
            alert.addButton(withTitle: "Hentikan dan keluar")
            guard alert.runModal() == .alertSecondButtonReturn else { return .terminateCancel }
        }
        guard session != nil else { return .terminateNow }
        quitWhenDone = true
        stopRun()
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        session?.signal(SIGKILL)
    }
}

let application = NSApplication.shared
private let controller = AppController()
application.setActivationPolicy(.regular)
application.delegate = controller
application.run()
