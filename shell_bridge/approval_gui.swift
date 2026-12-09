import AppKit
import Foundation
import Darwin

// Use global AppKit coordinates; displays can be left of or above the primary.
struct ApprovalWindowPlacement {
    static func screenIndex(at point: CGPoint, frames: [CGRect]) -> Int? {
        frames.firstIndex { $0.contains(point) }
    }

    static func origin(for size: CGSize, in visible: CGRect) -> CGPoint {
        // Keep the window centred on the selected display, not NSScreen.main.
        // For an oversized alert keep its lower-left controls reachable.
        CGPoint(x: visible.minX + max(0, (visible.width - size.width) / 2),
                y: visible.minY + max(0, (visible.height - size.height) / 2))
    }
}

// A heartbeat is advisory evidence, never an approval or service-management gate.
struct ApprovalBuildReport {
    static func describe(_ data: Data, appCommit: String, now: Date) -> String {
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              obj["kind"] as? String == "shell_bridge_health",
              let commit = obj["build_source_commit"] as? String,
              commit.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil,
              let version = obj["bridge_version"] as? String,
              version.range(of: "^[0-9]+$", options: .regularExpression) != nil,
              let pid = obj["publisher_pid"] as? Int, pid > 0,
              let stamp = obj["updated_at"] as? String,
              let date = ISO8601DateFormatter().date(from: stamp)
        else { return "Daemon heartbeat: unavailable or invalid" }
        let age = now.timeIntervalSince(date)
        let freshness = age >= -5 && age <= 120
        let integrity = obj["build_code_integrity"] as? String == "matches_manifest"
        let agreement = commit == appCommit
        let status: String
        if !freshness {
            status = "STALE or clock mismatch — running build unconfirmed"
        } else if !integrity {
            status = "Integrity unconfirmed — verify installed owner"
        } else if !agreement {
            status = "BUILD MISMATCH — approval app and daemon differ"
        } else {
            status = "Matching fresh heartbeat (advisory)"
        }
        return """
            Daemon heartbeat: \(status)
            Reported daemon: v\(version) · \(String(commit.prefix(12)))
            Daemon commit: \(commit)
            Publisher PID: \(pid)
            Heartbeat UTC: \(stamp)
            """
    }
}


struct ApprovalRequest: Codable {
    let `protocol`: Int
    let kind: String
    let request_id: String
    let category: String
    let explanation: String
    let cwd: String
    let command: String
    let payload_sha256: String
    let expires_at: Double
    let created_at: Double?
}

final class ApprovalController: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let approvalRoot: URL
    private let helperPath: String
    private let pythonPath: String
    private let instanceLabel: String
    private let bridgeVersion: String
    private let bridgeSourceCommit: String
    private let bridgeSourceUpdatedAt: String
    private var statusItem: NSStatusItem!
    private var lastDecisionError: String?
    // A summary cannot authorize. Exact payload must be inspected in this app session.
    private var reviewed: [String: String] = [:]
    private let menu = NSMenu(title: "Approvals")
    private var menuOpeningPoint: NSPoint?
    private var timer: Timer?
    // Bring each new payload to the foreground exactly once; deferral remains fail-closed.
    private var foregrounded: [String: String] = [:]
    private var activeReview: NSAlert?
    private var activeRequest: ApprovalRequest?
    private var aboutAlert: NSAlert?

    override init() {
        let info = Bundle.main.infoDictionary ?? [:]
        let root = info["ApprovalRoot"] as? String ?? ""
        helperPath = info["ApprovalHelperPath"] as? String ?? ""
        pythonPath = info["ApprovalPythonPath"] as? String ?? ""
        instanceLabel = info["ApprovalInstanceLabel"] as? String ?? "unidentified"
        bridgeVersion = info["BridgeVersion"] as? String ?? "Unknown"
        bridgeSourceCommit = info["BridgeSourceCommit"] as? String ?? "Unknown"
        bridgeSourceUpdatedAt = info["BridgeSourceUpdatedAt"] as? String ?? ""
        approvalRoot = URL(fileURLWithPath: root, isDirectory: true)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let iconURL = Bundle.main.url(forResource: "bridge-menubar", withExtension: "png"),
           let icon = NSImage(contentsOf: iconURL) {
            icon.size = NSSize(width: 18, height: 18)
            icon.isTemplate = true
            statusItem.button?.image = icon
            statusItem.button?.imagePosition = .imageLeft
            statusItem.button?.title = ""
        } else {
            statusItem.button?.title = "Bridge"
        }
        statusItem.button?.toolTip = "Bridge approvals: " + instanceLabel
        menu.delegate = self
        statusItem.menu = menu
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        // Capture the display of the actual click before submenu tracking or
        // activation can change the key window or move the pointer.
        if menu === self.menu { menuOpeningPoint = NSEvent.mouseLocation }
    }

    private func targetScreen(at point: NSPoint) -> NSScreen? {
        let screens = NSScreen.screens
        if let index = ApprovalWindowPlacement.screenIndex(at: point, frames: screens.map({ $0.frame })) {
            return screens[index]
        }
        // The clicked display may have disappeared since menu opening.
        if let index = ApprovalWindowPlacement.screenIndex(at: NSEvent.mouseLocation, frames: screens.map({ $0.frame })) {
            return screens[index]
        }
        return NSScreen.main ?? screens.first
    }

    private func positionWindow(_ window: NSWindow, at point: NSPoint) {
        guard let screen = targetScreen(at: point) else { return }
        window.setFrameOrigin(ApprovalWindowPlacement.origin(for: window.frame.size, in: screen.visibleFrame))
    }

    func applicationDidChangeScreenParameters(_ notification: Notification) {
        // Don't chase the cursor on ordinary display changes; only rescue a
        // window whose current screen no longer contains its centre.
        let windows = [activeReview?.window, aboutAlert?.window].compactMap { $0 }
        for window in windows where window.isVisible {
            let centre = NSPoint(x: window.frame.midX, y: window.frame.midY)
            if !NSScreen.screens.contains(where: { $0.frame.contains(centre) }) {
                positionWindow(window, at: NSEvent.mouseLocation)
            }
        }
    }

    private func pendingRequests() -> [ApprovalRequest] {
        let pending = approvalRoot.appendingPathComponent("pending", isDirectory: true)
        let fm = FileManager.default
        guard let urls = try? fm.contentsOfDirectory(at: pending, includingPropertiesForKeys: [.isRegularFileKey, .isSymbolicLinkKey], options: [.skipsHiddenFiles]) else { return [] }
        let decoder = JSONDecoder()
        let now = Date().timeIntervalSince1970
        return urls.compactMap { url in
            guard url.pathExtension == "json",
                  let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]),
                  values.isRegularFile == true, values.isSymbolicLink != true,
                  let data = try? Data(contentsOf: url),
                  let req = try? decoder.decode(ApprovalRequest.self, from: data),
                  req.protocol == 1, req.kind == "operator_approval_request", req.expires_at > now,
                  url.lastPathComponent == req.request_id + ".json"
            else { return nil }
            let decision = approvalRoot.appendingPathComponent("decisions/" + req.request_id + ".json")
            return fm.fileExists(atPath: decision.path) ? nil : req
        }.sorted { ($0.created_at ?? 0) < ($1.created_at ?? 0) }
    }

    private func short(_ text: String, _ limit: Int) -> String {
        let compact = text.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        guard compact.count > limit else { return compact }
        return String(compact.prefix(max(0, limit - 1))) + "…"
    }

    private func riskDescription(_ category: String) -> String {
        switch category {
        case "filesystem_delete":
            return "A file may be deleted permanently, including untracked work that Git cannot restore."
        case "filesystem_recursive_delete":
            return "Files or entire directories may be removed. Untracked content may be unrecoverable."
        case "git_destructive_local":
            return "Git reset or clean may permanently discard uncommitted or untracked work."
        case "trusted_operation":
            return "A verified installed helper will run outside the normal shell sandbox. Check the action and permitted roots."
        case "non_repository_filesystem_mutation":
            return "Files outside the Git repository may be changed. The effects may not be undoable."
        default:
            return "This action has elevated or uncertain effects. Reject it if the exact changes are unclear."
        }
    }

    @objc private func review(_ sender: NSMenuItem) {
        guard let requestID = sender.representedObject as? String,
              let req = pendingRequests().first(where: { $0.request_id == requestID }) else {
            refresh(); return
        }
        foregrounded[req.request_id] = req.payload_sha256
        reviewRequest(requestID: req.request_id, payloadHash: req.payload_sha256,
                      targetPoint: menuOpeningPoint ?? NSEvent.mouseLocation)
        // Only an explicit inspection enables approval from the summary menu.
        if activeRequest?.request_id == req.request_id,
           activeRequest?.payload_sha256 == req.payload_sha256 {
            reviewed[req.request_id] = req.payload_sha256
            refresh()
        }
    }

    private func reviewRequest(requestID: String, payloadHash: String, targetPoint: NSPoint) {
        guard let req = pendingRequests().first(where: {
            $0.request_id == requestID && $0.payload_sha256 == payloadHash
        }) else { refresh(); return }
        if let current = activeRequest, current.request_id == requestID,
           current.payload_sha256 == payloadHash, let alert = activeReview {
            positionWindow(alert.window, at: targetPoint)
            NSApp.activate(ignoringOtherApps: true)
            alert.window.makeKeyAndOrderFront(nil)
            return
        }
        closeReview()
        // Keep this a menu-bar accessory even during review. Accessory apps
        // can activate and present key windows without a Dock/Cmd-Tab entry.
        let detail = """
        Bridge instance: \(instanceLabel)
        Request: \(req.request_id)
        Scope / reason: \(req.category)
        Directory: \(req.cwd)
        Payload SHA-256: \(req.payload_sha256)
        Expires: \(Date(timeIntervalSince1970: req.expires_at))

        Agent description (unverified):
        \(req.explanation)

        Exact command (read the entire command before allowing):
        \(req.command)
        """
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 650, height: 380))
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = true
        let contents = NSTextView(frame: NSRect(x: 0, y: 0, width: 635, height: 380))
        contents.isEditable = false
        contents.isSelectable = true
        contents.isRichText = false
        contents.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
        contents.string = detail
        contents.minSize = NSSize(width: 635, height: 380)
        contents.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        contents.isVerticallyResizable = true
        contents.textContainer?.widthTracksTextView = false
        contents.textContainer?.containerSize = NSSize(width: 3000, height: CGFloat.greatestFiniteMagnitude)
        scroll.documentView = contents
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Review high-impact action: " + instanceLabel
        alert.informativeText = riskDescription(req.category) + " Inspect the exact command below before choosing Allow once."
        alert.accessoryView = scroll
        // Nonmodal: menu actions can always raise this review or reject a request.
        alert.addButton(withTitle: "Reject")
        alert.addButton(withTitle: "Review later")
        alert.addButton(withTitle: "Allow once")
        // runModal used to perform this layout implicitly. Nonmodal windows need it
        // before presentation so the entire command accessory is actually visible.
        alert.layout()
        let actions = [#selector(rejectReview(_:)), #selector(deferReview(_:)), #selector(allowReview(_:))]
        for (button, action) in zip(alert.buttons, actions) {
            button.target = self
            button.action = action
            button.keyEquivalent = ""
        }
        activeReview = alert
        activeRequest = req
        positionWindow(alert.window, at: targetPoint)
        NSApp.activate(ignoringOtherApps: true)
        alert.window.initialFirstResponder = contents
        alert.window.makeKeyAndOrderFront(nil)
        alert.window.makeFirstResponder(contents)
        refresh()
    }

    private func closeReview() {
        activeReview?.window.orderOut(nil)
        activeReview = nil
        activeRequest = nil
    }

    @objc private func deferReview(_ sender: NSButton) {
        closeReview()
        refresh()
    }

    @objc private func rejectReview(_ sender: NSButton) {
        guard let req = activeRequest else { return }
        decideRequest(req, "cancel")
    }

    @objc private func allowReview(_ sender: NSButton) {
        guard let req = activeRequest else { return }
        reviewed[req.request_id] = req.payload_sha256
        decideRequest(req, "allow")
    }

    @objc private func allow(_ sender: NSMenuItem) { decide(sender, "allow") }
    @objc private func reject(_ sender: NSMenuItem) { decide(sender, "cancel") }

    private func decide(_ sender: NSMenuItem, _ decision: String) {
        guard let requestID = sender.representedObject as? String,
              let req = pendingRequests().first(where: { $0.request_id == requestID }) else {
            refresh(); return
        }
        decideRequest(req, decision)
    }

    private func decideRequest(_ req: ApprovalRequest, _ decision: String) {
        guard pendingRequests().contains(where: {
            $0.request_id == req.request_id && $0.payload_sha256 == req.payload_sha256
        }) else {
            lastDecisionError = "Approval request changed or expired"
            refresh(); return
        }
        guard decision != "allow" || reviewed[req.request_id] == req.payload_sha256 else {
            lastDecisionError = "Inspect the exact command before allowing"
            refresh(); return
        }
        let pending = approvalRoot.appendingPathComponent("pending/" + req.request_id + ".json").path
        let out = approvalRoot.appendingPathComponent("decisions/" + req.request_id + ".json").path
        let process = Process()
        process.executableURL = URL(fileURLWithPath: pythonPath)
        process.arguments = [helperPath, "--decide", pending, out, decision]
        do {
            guard !pythonPath.isEmpty else {
                lastDecisionError = "Approval helper Python path is missing"
                refresh()
                return
            }
            try process.run()
            process.waitUntilExit()
            if process.terminationStatus == 0 {
                lastDecisionError = nil
                if activeRequest?.request_id == req.request_id { closeReview() }
            } else {
                lastDecisionError = "Approval decision failed (exit \(process.terminationStatus))"
            }
        } catch {
            lastDecisionError = "Approval decision failed: \(error.localizedDescription)"
        }
        refresh()
    }

    private func aboutUpdateDate() -> String {
        let parser = ISO8601DateFormatter()
        guard let updated = parser.date(from: bridgeSourceUpdatedAt) else {
            return "Unknown (build metadata unavailable)"
        }
        let formatter = DateFormatter()
        formatter.dateStyle = .medium
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        return formatter.string(from: updated) + " (UTC)"
    }

    private func daemonBuildReport() -> String {
        let unavailable = "Daemon heartbeat: unavailable — running build unconfirmed"
        let root = approvalRoot.deletingLastPathComponent()
        let url = root.appendingPathComponent("health.json")
        let home = FileManager.default.homeDirectoryForCurrentUser
        guard root.path.hasPrefix(home.path + "/"), let resolved = realpath(root.path, nil) else { return unavailable }
        defer { free(resolved) }
        guard String(validatingUTF8: resolved) == root.path else { return unavailable }
        var node = root
        while node.path != home.path {
            var info = stat()
            guard lstat(node.path, &info) == 0,
                  (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFDIR),
                  info.st_uid == getuid(), (info.st_mode & 0o022) == 0 else { return unavailable }
            node.deleteLastPathComponent()
        }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return unavailable }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        let limit = 1 << 20
        guard fstat(fd, &info) == 0,
              (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG),
              info.st_uid == getuid(), (info.st_mode & 0o022) == 0,
              info.st_nlink == 1, info.st_size >= 0, info.st_size < Int64(limit)
        else { return unavailable }
        var data = Data()
        do {
            while data.count < limit {
                guard let chunk = try handle.read(upToCount: min(65536, limit - data.count)),
                      !chunk.isEmpty else { break }
                data.append(chunk)
            }
        } catch { return unavailable }
        guard data.count == Int(info.st_size), data.count < limit else { return unavailable }
        return ApprovalBuildReport.describe(data, appCommit: bridgeSourceCommit, now: Date())
    }

    private func aboutDetails() -> String {
        """
        Approval app: v\(bridgeVersion) · \(String(bridgeSourceCommit.prefix(12)))
        Last updated (app source): \(aboutUpdateDate())
        App commit: \(bridgeSourceCommit)

        \(daemonBuildReport())

        Developed by Tomas Laurenzo
        Website: https://laurenzo.net
        Email: tomas@laurenzo.net

        Approvals require explicit command inspection before Allow once.
        No identity authentication. Use maintenance Verify installed owner for authoritative verification.
        """
    }

    @objc private func showAbout(_ sender: NSMenuItem) {
        let targetPoint = menuOpeningPoint ?? NSEvent.mouseLocation
        if let alert = aboutAlert {
            alert.informativeText = aboutDetails()
            alert.layout()
            positionWindow(alert.window, at: targetPoint)
            NSApp.activate(ignoringOtherApps: true)
            alert.window.makeKeyAndOrderFront(nil)
            return
        }
        let alert = NSAlert()
        alert.messageText = "Local Executor Bridge"
        alert.informativeText = aboutDetails()
        alert.alertStyle = .informational
        let ok = alert.addButton(withTitle: "OK")
        ok.target = self
        ok.action = #selector(closeAbout(_:))
        ok.keyEquivalent = ""
        let website = alert.addButton(withTitle: "Website")
        website.target = self
        website.action = #selector(openAboutWebsite(_:))
        website.keyEquivalent = ""
        let email = alert.addButton(withTitle: "Email")
        email.target = self
        email.action = #selector(openAboutEmail(_:))
        email.keyEquivalent = ""
        alert.layout()
        aboutAlert = alert
        positionWindow(alert.window, at: targetPoint)
        NSApp.activate(ignoringOtherApps: true)
        alert.window.makeKeyAndOrderFront(nil)
    }

    @objc private func openAboutWebsite(_ sender: NSButton) {
        if let url = URL(string: "https://laurenzo.net") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openAboutEmail(_ sender: NSButton) {
        if let url = URL(string: "mailto:tomas@laurenzo.net") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func closeAbout(_ sender: NSButton) {
        aboutAlert?.window.orderOut(nil)
        aboutAlert = nil
    }

    @objc private func quit(_ sender: NSMenuItem) { NSApp.terminate(nil) }

    private func disabledItem(_ title: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.isEnabled = false
        return item
    }

    private func proposedUpdate() -> String? {
        // A display hint only. The independent controller verifies the exact
        // receipt, installed release and canonical CI before offering staging.
        let url = approvalRoot.deletingLastPathComponent()
            .appendingPathComponent("maintenance-proposals/latest.json")
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var st = stat()
        guard fstat(fd, &st) == 0, (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG),
              st.st_uid == getuid(), (st.st_mode & 0o077) == 0, st.st_nlink == 1,
              st.st_size > 0, st.st_size < 65536,
              let data = try? handle.read(upToCount: 65536),
              data.count == Int(st.st_size),
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              value["kind"] as? String == "bridge_update_proposal",
              value["current_commit"] as? String == bridgeSourceCommit,
              let target = value["target_commit"] as? String,
              target.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil,
              let expiry = value["expires_at"] as? Double,
              expiry > Date().timeIntervalSince1970 else { return nil }
        return target
    }

    @objc private func openProposedUpdate(_ sender: NSMenuItem) {
        guard let target = sender.representedObject as? String,
              proposedUpdate() == target else { refresh(); return }
        // A deliberate local click opens the fixed sibling app. The proposal
        // cannot supply an app path or invoke a maintenance operation.
        let bundle = Bundle.main.bundleURL.deletingLastPathComponent()
            .appendingPathComponent("Local Executor Maintenance.app")
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.arguments = ["--review-update-proposal", target]
        NSWorkspace.shared.openApplication(at: bundle, configuration: configuration) { _, error in
            if let error = error {
                DispatchQueue.main.async { self.lastDecisionError = error.localizedDescription; self.refresh() }
            }
        }
    }

    private func refresh() {
        let records = pendingRequests()
        // Retire stale windows without recording a decision or replaying a request.
        if let req = activeRequest, !records.contains(where: {
            $0.request_id == req.request_id && $0.payload_sha256 == req.payload_sha256
        }) { closeReview() }
        menu.autoenablesItems = false
        menu.removeAllItems()
        menu.addItem(disabledItem("Local Executor Bridge v" + bridgeVersion + " · " + String(bridgeSourceCommit.prefix(12))))
        if let lastDecisionError {
            menu.addItem(disabledItem("Error: " + short(lastDecisionError, 100)))
        }
        menu.addItem(.separator())
        if records.isEmpty {
            menu.addItem(disabledItem("No approvals pending"))
        } else {
            for req in records {
                let item = NSMenuItem(title: short(req.explanation.isEmpty ? req.request_id : req.explanation, 72), action: nil, keyEquivalent: "")
                let submenu = NSMenu(title: "Approval")
                submenu.autoenablesItems = false
                submenu.addItem(disabledItem("What: " + short(req.explanation.isEmpty ? req.request_id : req.explanation, 110)))
                submenu.addItem(disabledItem("Why: " + short(req.category.replacingOccurrences(of: "_", with: " "), 110)))
                submenu.addItem(disabledItem("Where: " + short(req.cwd, 110)))
                submenu.addItem(.separator())
                let reviewItem = NSMenuItem(title: "Inspect exact command…", action: #selector(review(_:)), keyEquivalent: "")
                reviewItem.target = self
                reviewItem.representedObject = req.request_id
                submenu.addItem(reviewItem)
                let allowItem = NSMenuItem(title: "Allow once", action: #selector(allow(_:)), keyEquivalent: "")
                allowItem.isEnabled = reviewed[req.request_id] == req.payload_sha256
                allowItem.target = self
                allowItem.representedObject = req.request_id
                submenu.addItem(allowItem)
                let rejectItem = NSMenuItem(title: "Reject", action: #selector(reject(_:)), keyEquivalent: "")
                rejectItem.target = self
                rejectItem.representedObject = req.request_id
                submenu.addItem(rejectItem)
                item.submenu = submenu
                menu.addItem(item)
            }
        }
        let target = proposedUpdate()
        statusItem.button?.title = (records.isEmpty ? "" : " \(records.count)") + (target == nil ? "" : " ↑")
        if let target {
            menu.addItem(.separator())
            let update = NSMenuItem(title: "Review proposed update " + String(target.prefix(12)) + "…",
                                    action: #selector(openProposedUpdate(_:)), keyEquivalent: "")
            update.target = self
            update.representedObject = target
            menu.addItem(update)
        }
        if activeReview == nil, let req = records.first(where: {
            foregrounded[$0.request_id] != $0.payload_sha256
        }) {
            foregrounded[req.request_id] = req.payload_sha256
            DispatchQueue.main.async { [weak self] in
                self?.reviewRequest(requestID: req.request_id, payloadHash: req.payload_sha256,
                                    targetPoint: NSEvent.mouseLocation)
            }
        }
        menu.addItem(.separator())
        let about = NSMenuItem(title: "About Local Executor Bridge", action: #selector(showAbout(_:)), keyEquivalent: "")
        about.target = self
        menu.addItem(about)
        menu.addItem(.separator())
        let quit = NSMenuItem(title: "Quit approval queue", action: #selector(quit(_:)), keyEquivalent: "")
        quit.target = self
        menu.addItem(quit)
    }
}

let app = NSApplication.shared
let delegate = ApprovalController()
app.delegate = delegate
app.run()

