import AppKit
import CryptoKit
import Foundation
import Darwin
import UniformTypeIdentifiers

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
              version.range(of: #"^[0-9]+(?:\.[0-9]+)*$"#, options: .regularExpression) != nil,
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
    let scope_id: String?
    let scope: PermissionScope?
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

struct PermissionScope: Codable {
    let conversation: String?
    let directory: String
    let effective: String
    let category: String
    let exact_action: String?
    let roots: [String]
    let reads: [String]
    let network: Bool?

    var description: String {
        let writes = roots.isEmpty ? "None" : roots.joined(separator: "\n  ")
        let reading = reads.isEmpty ? "No additional read roots listed" : reads.joined(separator: "\n  ")
        return """
        Working directory: \(directory)
        Files that can be read:
          \(reading)
        Files that can be written:
          \(writes)
        Network access: \(network == true ? "Allowed" : network == false ? "Not allowed" : "Not specified by this plan")
        """
    }
}

struct SavedPermission: Decodable {
    let scope: PermissionScope
    let decision: String
    let decided_at: Double
    let payload_sha256: String
}

private final class UpdateConsentButton: NSButton {
    private(set) var trackingClick = false
    override var acceptsFirstResponder: Bool { false }
    override func mouseDown(with event: NSEvent) {
        guard event.type == .leftMouseDown else { return }
        trackingClick = true
        defer { trackingClick = false }
        super.mouseDown(with: event)
    }
}

final class ApprovalController: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let approvalRoot: URL
    private let stateRoot: URL
    private let helperPath: String
    private let pythonPath: String
    private let instanceLabel: String
    private let bridgeVersion: String
    private let bridgeSourceCommit: String
    private let bridgeSourceUpdatedAt: String
    private let integratedMenu: Bool
    private var bootstrapUpdate: Bool
    private var permissionTimer: Timer?
    private var pendingAction: [String]?
    private var updateBusy = false
    private var updatePanel: NSPanel?
    private var updateNotice: NSAlert?
    private var approvedUpdate: (commit: String, fingerprint: String)?
    private var updateMode: String?
    private var cleanupMode: String?
    private var cleanupStatus: String?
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
        integratedMenu = info["BridgeMenuSchema"] as? Int == 1
        bootstrapUpdate = CommandLine.arguments.dropFirst().elementsEqual(["--bootstrap-update"])
        let directory = URL(fileURLWithPath: root, isDirectory: true)
        stateRoot = directory.deletingLastPathComponent()
        approvalRoot = integratedMenu ? directory.appendingPathComponent("menu-v1") : directory
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        if integratedMenu && bootstrapUpdate {
            DispatchQueue.main.async { self.prepareUpdate(expected: self.bridgeSourceCommit) }
            return
        }
        startMenu()
    }

    private func startMenu() {
        guard statusItem == nil else { return }
        bootstrapUpdate = false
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
        statusItem.button?.toolTip = "Local Executor Bridge v" + bridgeVersion
        menu.delegate = self
        statusItem.menu = menu
        refresh()
        if integratedMenu {
            permissionTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
                self?.pollPermissions()
            }
            timer = Timer.scheduledTimer(withTimeInterval: 900, repeats: true) { [weak self] _ in
                // Startup can overlap a release handoff holding the operator lock.
                // Re-read an unavailable preference, without replaying any operation.
                guard let self, !self.updateBusy, self.updatePanel == nil else { return }
                if self.cleanupMode == nil { self.refreshUpdatePolicy() }
                else { self.checkAutomaticUpdates() }
            }
            DispatchQueue.main.async { self.refreshUpdatePolicy() }
            return
        }
        timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        // Capture the display of the actual click before submenu tracking or
        // activation can change the key window or move the pointer.
        if menu === self.menu { menuOpeningPoint = NSEvent.mouseLocation }
        if integratedMenu { refreshBridgeMenu() }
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
            if integratedMenu,
               fm.fileExists(atPath: stateRoot.appendingPathComponent("requests/" + req.request_id + "/finished.json").path) {
                return nil
            }
            if let scope = req.scope_id,
               fm.fileExists(atPath: approvalRoot.appendingPathComponent("rules/" + scope + "/" + req.payload_sha256 + ".json").path) { return nil }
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
        case "conversation_read_only":
            return "The conversation requests a read-only search or command in the displayed sandbox."
        case "conversation_repository":
            return "The conversation requests repository access. Check the writable roots and network setting."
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
        let scopeText = req.scope?.description ?? "Working directory: \(req.cwd)"
        let detail = """
        WHAT THE AGENT IS ASKING TO DO (agent summary, unverified)
        \(req.explanation)

        ACCESS AND EFFECT
        \(riskDescription(req.category))
        \(scopeText)

        APPROVAL
        Allow once applies only to this request. It does not grant future access.
        The request expires at \(Date(timeIntervalSince1970: req.expires_at)).

        EXACT ACTION
        Exact command (read the entire command before allowing):
        \(req.command)

        TECHNICAL IDENTIFIERS
        Bridge: \(instanceLabel)
        Request: \(req.request_id)
        Category: \(req.category)
        Conversation key: \(req.scope?.conversation ?? "Unsigned request")
        Payload fingerprint: \(req.payload_sha256)
        """
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 650, height: 420))
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = false
        let contents = NSTextView(frame: NSRect(x: 0, y: 0, width: 635, height: 420))
        contents.isEditable = false
        contents.isSelectable = true
        contents.isRichText = false
        contents.font = NSFont.systemFont(ofSize: 13)
        // Make formatting/control characters visible instead of letting caller
        // text hide content or reorder the displayed approval.
        contents.string = detail.unicodeScalars.map { scalar in
            if scalar.value == 10 || scalar.value == 9 { return String(scalar) }
            if CharacterSet.controlCharacters.contains(scalar) || CharacterSet.illegalCharacters.contains(scalar) ||
                (0x202A...0x202E).contains(scalar.value) || (0x2066...0x2069).contains(scalar.value) ||
                scalar.value == 0x200E || scalar.value == 0x200F {
                return String(format: "\\u{%04X}", scalar.value)
            }
            return String(scalar)
        }.joined()
        contents.minSize = NSSize(width: 635, height: 420)
        contents.maxSize = NSSize(width: 635, height: CGFloat.greatestFiniteMagnitude)
        contents.isVerticallyResizable = true
        contents.isHorizontallyResizable = false
        contents.textContainer?.widthTracksTextView = true
        contents.textContainer?.containerSize = NSSize(width: 635, height: CGFloat.greatestFiniteMagnitude)
        scroll.documentView = contents
        let alert = NSAlert()
        alert.alertStyle = .warning
        let heading = req.category.hasPrefix("conversation_") ? "Bridge permission request" : "Review high-impact action"
        alert.messageText = heading + " · " + instanceLabel
        alert.informativeText = riskDescription(req.category) + " Review the scope and exact action before allowing."
        alert.accessoryView = scroll
        // Nonmodal: menu actions can always raise this review or reject a request.
        if integratedMenu { alert.addButton(withTitle: "Deny once") }
        else { alert.addButton(withTitle: "Reject") }
        alert.addButton(withTitle: "Review later")
        alert.addButton(withTitle: "Allow once")
        var actions = [#selector(rejectReview(_:)), #selector(deferReview(_:)), #selector(allowReview(_:))]
        if integratedMenu {
            alert.addButton(withTitle: "Deny this action until lifted")
            actions.append(#selector(denyForever))
        }
        // runModal used to perform this layout implicitly. Nonmodal windows need it
        // before presentation so the entire command accessory is actually visible.
        alert.layout()
        for (button, action) in zip(alert.buttons, actions) {
            button.target = self
            button.action = action
            button.keyEquivalent = ""
        }
        activeReview = alert
        activeRequest = req
        alert.window.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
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

    @objc private func denyForever() {
        if let request = activeRequest { decideRequest(request, "forever") }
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
        if integratedMenu {
            runBridgeUpdate(["menu-permission", "--request-id", req.request_id, "--fingerprint",
                             req.payload_sha256, "--decision", decision]) { success, output in
                if success {
                    if self.activeRequest?.payload_sha256 == req.payload_sha256 { self.closeReview() }
                    self.refresh()
                } else { self.updateMessage("Permission decision failed", output) }
            }
            return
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
        let root = stateRoot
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
        Local Executor Bridge: v\(bridgeVersion) · \(String(bridgeSourceCommit.prefix(12)))
        Last updated (app source): \(aboutUpdateDate())
        App commit: \(bridgeSourceCommit)

        \(daemonBuildReport())

        Developed by Tomas Laurenzo
        Website: https://laurenzo.net
        Email: tomas@laurenzo.net

        Approvals require explicit command inspection before Allow once.
        The heartbeat is advisory. The bridge update controller verifies the installed owner before any restart.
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
        let url = stateRoot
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
        if integratedMenu {
            prepareUpdate(expected: target)
            return
        }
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

    fileprivate func verifiedUpdateInvocation(_ arguments: [String]) -> (URL, URL, [String])? {
        let home = URL(fileURLWithPath: NSHomeDirectory()).resolvingSymlinksInPath()
        let base = home.appendingPathComponent(".local/share/local-executor-bridge-releases/" + bridgeSourceCommit)
        let bundle = base.appendingPathComponent("Local Executor Approval.app")
        guard bridgeSourceCommit.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil,
              Bundle.main.bundleURL.resolvingSymlinksInPath().path == bundle.path,
              base.resolvingSymlinksInPath().path == base.path else { return nil }
        var node = base
        while node.path != home.path {
            var info = stat()
            guard lstat(node.path, &info) == 0,
                  info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR),
                  info.st_uid == getuid(), info.st_mode & 0o022 == 0 else { return nil }
            node.deleteLastPathComponent()
        }
        func read(_ file: URL, limit: Int, privateFile: Bool = false, system: Bool = false) -> Data? {
            guard file.resolvingSymlinksInPath().path == file.path else { return nil }
            let fd = open(file.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
            guard fd >= 0 else { return nil }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? handle.close() }
            var info = stat()
            guard fstat(fd, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
                  info.st_size > 0, info.st_size < limit, info.st_mode & 0o002 == 0,
                  system ? info.st_uid == 0 || info.st_uid == getuid()
                         : info.st_uid == getuid() && info.st_nlink == 1 &&
                           info.st_mode & (privateFile ? 0o077 : 0o022) == 0,
                  let bytes = try? handle.read(upToCount: limit), bytes.count == info.st_size else { return nil }
            return bytes
        }
        func sha(_ bytes: Data) -> String {
            SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        }
        let installManifest = base.appendingPathComponent("install-manifest.json")
        let configFile = home.appendingPathComponent(".config/local-executor-bridge-releases/" +
                                                     bridgeSourceCommit + "/config.json")
        guard let bytes = read(installManifest, limit: 65536, privateFile: true),
              let manifest = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              manifest["source_commit"] as? String == bridgeSourceCommit,
              let config = read(configFile, limit: 65536, privateFile: true),
              sha(config) == manifest["config_sha256"] as? String,
              let settings = try? JSONSerialization.jsonObject(with: config) as? [String: Any],
              settings["bridge_menu_schema"] as? Int == 1,
              settings["operator_confirmation_mode"] as? String == "reject",
              settings["operator_approval_app"] as? String == bundle.path,
              let root = settings["allowed_root"] as? String, root.hasPrefix("/"), root != "/",
              !base.path.hasPrefix(root + "/"), !root.hasPrefix(base.path + "/"), root != base.path,
              let info = read(bundle.appendingPathComponent("Contents/Info.plist"), limit: 65536),
              sha(info) == manifest["approval_app_info_sha256"] as? String,
              let executable = read(bundle.appendingPathComponent("Contents/MacOS/local-executor-approval"),
                                    limit: 64 * 1024 * 1024),
              sha(executable) == manifest["approval_app_executable_sha256"] as? String,
              let python = manifest["maintenance_python_path"] as? String, python.hasPrefix("/"),
              !python.hasPrefix(root + "/"), python != root,
              URL(fileURLWithPath: pythonPath).resolvingSymlinksInPath().path == python,
              let runtime = read(URL(fileURLWithPath: python), limit: 128 * 1024 * 1024, system: true),
              sha(runtime) == manifest["maintenance_python_sha256"] as? String else { return nil }
        for name in ["operator_stage", "operator_quiescence", "v6_consolidate", "bridge",
                     "local_model", "project_model_protocol", "project_model_profiles", "project_model_broker",
                     "operator_retirement", "workspace", "workspace_retirement"] {
            guard let asset = read(base.appendingPathComponent(name + ".py"), limit: 1 << 20),
                  sha(asset) == manifest[name + "_sha256"] as? String else { return nil }
        }
        let launcher = "import runpy,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent)); sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        let script = base.appendingPathComponent("operator_stage.py").path
        return (URL(fileURLWithPath: python), base, ["-I", "-S", "-B", "-c", launcher, script] + arguments)
    }

    private func runBridgeUpdate(_ arguments: [String], completion: @escaping (Bool, String) -> Void) {
        let isPermission = arguments.first == "menu-permission"
        guard !updateBusy || isPermission, let (python, base, invocation) = verifiedUpdateInvocation(arguments) else {
            completion(false, "The exact bridge update controller or interpreter could not be verified.")
            return
        }
        if !isPermission { updateBusy = true }
        if !bootstrapUpdate { refresh() }
        let home = NSHomeDirectory()
        DispatchQueue.global(qos: .userInitiated).async {
            let task = Process()
            let pipe = Pipe()
            task.executableURL = python
            task.currentDirectoryURL = base
            task.arguments = invocation
            task.standardInput = FileHandle.nullDevice
            task.standardOutput = pipe
            task.standardError = pipe
            task.environment = ["HOME": home, "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"]
            var succeeded = false
            var output = ""
            do {
                try task.run()
                pipe.fileHandleForWriting.closeFile()
                var data = Data()
                var oversized = false
                while true {
                    let part = pipe.fileHandleForReading.availableData
                    if part.isEmpty { break }
                    if data.count + part.count <= 262144 { data.append(part) }
                    else { oversized = true }
                }
                task.waitUntilExit()
                succeeded = !oversized && task.terminationStatus == 0
                output = oversized ? "Bridge controller returned oversized output." :
                    String(decoding: data, as: UTF8.self)
            } catch {
                output = error.localizedDescription
            }
            let response = (succeeded, output)
            DispatchQueue.main.async {
                if !isPermission { self.updateBusy = false }
                if !self.bootstrapUpdate { self.refresh() }
                completion(response.0, response.1)
            }
        }
    }

    private func updateMessage(_ heading: String, _ body: String) {
        updateNotice?.window.orderOut(nil)
        let alert = NSAlert()
        alert.messageText = heading
        alert.informativeText = String(body.suffix(4000))
        let dismiss = alert.addButton(withTitle: "OK")
        dismiss.target = self
        dismiss.action = #selector(dismissUpdateMessage)
        alert.layout()
        updateNotice = alert
        NSApp.activate(ignoringOtherApps: true)
        positionWindow(alert.window, at: menuOpeningPoint ?? NSEvent.mouseLocation)
        alert.window.makeKeyAndOrderFront(nil)
    }

    @objc private func dismissUpdateMessage() {
        updateNotice?.window.orderOut(nil)
        updateNotice = nil
        if bootstrapUpdate { NSApp.terminate(nil) }
    }

    private func prepareUpdate(expected: String?) {
        guard !updateBusy, updatePanel == nil else { return }
        var args = ["bridge-update-preview"]
        if let expected { args += ["--expected", expected] }
        if bootstrapUpdate { args.append("--bootstrap") }
        runBridgeUpdate(args) { success, output in
            guard success, let value = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any] else {
                self.updateMessage("Bridge update paused", output)
                return
            }
            if value["kind"] as? String == "bridge_update_current" {
                self.updateMessage("Bridge is up to date", "The installed release matches canonical main.")
                return
            }
            guard value["kind"] as? String == "maintenance_activation",
                  let commit = value["commit"] as? String,
                  commit.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil,
                  let fingerprint = value["fingerprint"] as? String,
                  fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else {
                self.updateMessage("Bridge update paused", "The activation review could not be verified.")
                return
            }
            self.approvedUpdate = (commit, fingerprint)
            self.presentUpdateReview("Restart into the verified bridge release",
                                     detail: "This replaces the running bridge with the exact verified release and restarts it after the required idle/drain checks. Review the configuration changes and release details below.\n\n" + self.readablePolicy(value),
                                     button: "Install and Restart", action: #selector(self.confirmUpdate(_:)))
        }
    }

    private func presentUpdateReview(_ title: String, detail: String, button: String, action: Selector) {
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 760, height: 485),
                            styleMask: [.titled], backing: .buffered, defer: false)
        panel.title = title
        let scroll = NSScrollView(frame: NSRect(x: 16, y: 65, width: 728, height: 400))
        scroll.hasVerticalScroller = true
        let text = NSTextView(frame: scroll.bounds)
        text.isEditable = false
        text.isVerticallyResizable = true
        text.autoresizingMask = [.width]
        text.font = NSFont.systemFont(ofSize: 13)
        text.isHorizontallyResizable = false
        text.textContainer?.widthTracksTextView = true
        text.string = detail
        scroll.documentView = text
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelUpdateReview))
        cancel.frame = NSRect(x: 486, y: 16, width: 80, height: 36)
        cancel.keyEquivalent = "\u{1b}"
        let accept = UpdateConsentButton(frame: NSRect(x: 574, y: 16, width: 169, height: 36))
        accept.title = button
        accept.bezelStyle = .rounded
        accept.target = self
        accept.action = action
        panel.contentView?.addSubview(scroll)
        panel.contentView?.addSubview(cancel)
        panel.contentView?.addSubview(accept)
        updatePanel = panel
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.hidesOnDeactivate = false
        panel.level = .floating
        NSApp.activate(ignoringOtherApps: true)
        positionWindow(panel, at: menuOpeningPoint ?? NSEvent.mouseLocation)
        panel.makeKeyAndOrderFront(nil)
        panel.orderFrontRegardless()
        panel.makeFirstResponder(text)
    }

    @objc private func cancelUpdateReview() {
        closeUpdateReview()
        if bootstrapUpdate { NSApp.terminate(nil) }
    }

    private func closeUpdateReview() {
        updatePanel?.orderOut(nil)
        updatePanel = nil
        approvedUpdate = nil
        pendingAction = nil
    }

    @objc private func confirmUpdate(_ button: UpdateConsentButton) {
        guard button.trackingClick, let (commit, fingerprint) = approvedUpdate else { return }
        closeUpdateReview()
        var args = ["bridge-update-apply", "--expected", commit, "--fingerprint", fingerprint]
        if bootstrapUpdate { args.append("--bootstrap") }
        runBridgeUpdate(args) { success, output in
            if success && self.bootstrapUpdate { self.startMenu() }
            self.updateMessage(success ? "Bridge updated" : "Bridge update paused", output)
        }
    }

    @objc private func checkForUpdates() { prepareUpdate(expected: nil) }

    @objc private func reviewInterruptedUpdate() {
        guard !updateBusy, updatePanel == nil else { return }
        runBridgeUpdate(["bridge-update-reconcile", "--expected", bridgeSourceCommit]) { success, output in
            guard success,
                  let value = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any],
                  value["kind"] as? String == "upgrade_reconciliation",
                  let fingerprint = value["fingerprint"] as? String,
                  fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil
            else {
                self.updateMessage("No recovery step available", output)
                return
            }
            self.approvedUpdate = (self.bridgeSourceCommit, fingerprint)
            self.presentUpdateReview("Recover the interrupted bridge update",
                                     detail: "This applies only the verified recovery step shown below. It does not authorise an unrelated update or operation.\n\n" + self.readablePolicy(value),
                                     button: "Apply Recovery Step", action: #selector(self.confirmRecovery(_:)))
        }
    }

    @objc private func confirmRecovery(_ button: UpdateConsentButton) {
        guard button.trackingClick, let (commit, fingerprint) = approvedUpdate else { return }
        closeUpdateReview()
        runBridgeUpdate(["bridge-update-reconcile", "--expected", commit, "--fingerprint", fingerprint]) { success, output in
            self.updateMessage(success ? "Recovery step verified" : "Recovery paused", output)
        }
    }

    private func refreshUpdatePolicy() {
        runBridgeUpdate(["bridge-update-policy"]) { success, output in
            if success, let value = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any] {
                self.updateMode = value["mode"] as? String
                self.refresh()
            }
            // Load the preference separately so an interrupted pass still
            // leaves the operator a way to turn off future cleanup.
            self.runBridgeUpdate(["bridge-worktree-policy"]) { ok, policy in
                self.showCleanupResult(ok, policy)
                self.checkAutomaticUpdates()
            }
        }
    }

    private func checkAutomaticUpdates() {
        guard updatePanel == nil, !updateBusy else { return }
        guard updateMode == "automatic" else { checkWorktrees(); return }
        runBridgeUpdate(["bridge-update-auto"]) { success, output in
            self.lastDecisionError = success ? nil : self.short(output, 180)
            self.refresh()
            self.checkWorktrees()
        }
    }

    private func checkWorktrees() {
        guard integratedMenu, !bootstrapUpdate, !updateBusy, updatePanel == nil,
              cleanupMode == "automatic" else { return }
        runBridgeUpdate(["bridge-worktree-auto"]) { [self] success, output in
            self.showCleanupResult(success, output)
            if success, let result = try? JSONSerialization.jsonObject(
                with: Data(output.utf8)) as? [String: Any],
                result["continue_cleanup"] as? Bool == true {
                DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in
                    self?.checkWorktrees()
                }
            }
        }
    }

    private func showCleanupResult(_ success: Bool, _ output: String) {
        guard success,
              let result = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any],
              let mode = result["mode"] as? String else {
            cleanupStatus = "Cleanup held · " + short(output, 140)
            refresh()
            return
        }
        cleanupMode = mode
        cleanupStatus = result["summary"] as? String
        refresh()
    }

    @objc private func enableCleanup() {
        guard !updateBusy, updatePanel == nil else { return }
        presentUpdateReview("Automatically clean up verified worktrees?",
                            detail: "The bridge checks every 15 minutes. Each idle pause can release one verified checkout. Integrated jobs normally need a receipt and 14 days. Separately selected jobs need 30 idle days. Explicit checkout selection allows failed or unfinished jobs backed by exact GitHub branches, with another check 30 seconds after success. Branches, job records and shared LFS data stay on disk.",
                            button: "Enable Cleanup", action: #selector(confirmCleanup(_:)))
    }

    @objc private func confirmCleanup(_ button: UpdateConsentButton) {
        guard button.trackingClick else { return }
        closeUpdateReview()
        setCleanupMode("automatic")
    }

    @objc private func disableCleanup() { setCleanupMode("off") }

    private func setCleanupMode(_ mode: String) {
        guard !updateBusy, updatePanel == nil else { return }
        runBridgeUpdate(["bridge-worktree-policy", "--cleanup-mode", mode]) { success, output in
            self.showCleanupResult(success, output)
            if success && mode == "automatic" { self.checkWorktrees() }
        }
    }

    @objc private func useAutomaticUpdates() {
        guard !updateBusy, updatePanel == nil else { return }
        presentUpdateReview("Use automatic bridge updates",
                            detail: "The bridge will download and qualify exact canonical releases on this Mac. When all checks pass, it will drain work and restart without asking for each release. You can return to review mode from the bridge menu.",
                            button: "Enable Automatic", action: #selector(confirmAutomatic(_:)))
    }

    @objc private func confirmAutomatic(_ button: UpdateConsentButton) {
        guard button.trackingClick else { return }
        closeUpdateReview()
        setUpdateMode("automatic")
    }

    @objc private func reviewEveryUpdate() { setUpdateMode("review") }

    private func setUpdateMode(_ mode: String) {
        guard !updateBusy, updatePanel == nil else { return }
        runBridgeUpdate(["bridge-update-policy", "--update-mode", mode]) { success, output in
            if success {
                self.updateMode = mode
                self.refresh()
            } else {
                self.updateMessage("Update policy could not be saved", output)
            }
        }
    }

    private func pollPermissions() {
        let requests = pendingRequests()
        if let current = activeRequest, !requests.contains(where: { $0.payload_sha256 == current.payload_sha256 }) {
            closeReview()
        }
        statusItem.button?.title = requests.isEmpty ? "" : " \(requests.count)"
        guard activeReview == nil, updatePanel == nil,
              let request = requests.first(where: { foregrounded[$0.request_id] != $0.payload_sha256 }) else { return }
        foregrounded[request.request_id] = request.payload_sha256
        reviewRequest(requestID: request.request_id, payloadHash: request.payload_sha256, targetPoint: NSEvent.mouseLocation)
    }

    private func savedPermissions() -> NSMenu {
        let submenu = NSMenu()
        let files = FileManager.default
        let root = approvalRoot.appendingPathComponent("rules")
        let entries = files.enumerator(at: root, includingPropertiesForKeys: nil)
        while let file = entries?.nextObject() as? URL {
            guard file.pathExtension == "json",
                  !files.fileExists(atPath: approvalRoot.appendingPathComponent("revoked/" + file.lastPathComponent).path),
                  let data = try? Data(contentsOf: file),
                  let rule = try? JSONDecoder().decode(SavedPermission.self, from: data) else { continue }
            guard rule.decision == "forever" else { continue }
            let label = "Denied until lifted"
            let item = submenu.addItem(withTitle: label + " · " + rule.scope.category + " · " + rule.scope.directory,
                                       action: #selector(reviewRule(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = rule
        }
        if submenu.items.isEmpty { submenu.addItem(disabledItem("No active permissions or denials")) }
        return submenu
    }

    @objc private func reviewRule(_ sender: NSMenuItem) {
        guard updatePanel == nil, let rule = sender.representedObject as? SavedPermission else { return }
        pendingAction = ["menu-permission", "--decision", "revoke", "--fingerprint", rule.payload_sha256]
        presentUpdateReview("\(sender.title)", detail: rule.scope.description + "\n\nExact action:\n" + (rule.scope.exact_action ?? "Legacy scope") + "\n\nLifting this rule restores review for future requests.",
                            button: "Lift rule", action: #selector(confirmAction(_:)))
    }

    @objc private func confirmAction(_ button: UpdateConsentButton) {
        guard button.trackingClick, let args = pendingAction else { return }
        closeUpdateReview()
        runBridgeUpdate(args) { success, output in
            self.updateMessage(success ? "Bridge policy updated" : "Policy change paused", output)
        }
    }

    // Keep every returned value visible; change presentation, not the signed
    // preview or the fingerprint used by the independently verified apply.
    private func readablePolicy(_ value: Any, indent: String = "") -> String {
        if let object = value as? [String: Any] {
            return object.keys.sorted().map { key in
                let label = key.replacingOccurrences(of: "_", with: " ").capitalized
                let child = object[key]!
                if child is [String: Any] || child is [Any] {
                    return indent + label + ":\n" + readablePolicy(child, indent: indent + "  ")
                }
                return indent + label + ": " + readablePolicy(child)
            }.joined(separator: "\n")
        }
        if let items = value as? [Any] {
            if items.isEmpty { return indent + "None" }
            return items.map { indent + "• " + readablePolicy($0, indent: indent + "  ") }.joined(separator: "\n")
        }
        if value is NSNull { return indent + "Not specified" }
        return indent + String(describing: value)
    }

    private func previewModel(_ command: String, _ arguments: [String], _ kind: String) {
        guard updatePanel == nil else { return }
        runBridgeUpdate([command + "-preview"] + arguments) { success, output in
            guard success, let value = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any],
                  value["kind"] as? String == kind, value["release_commit"] as? String == self.bridgeSourceCommit,
                  let fingerprint = value["fingerprint"] as? String,
                  fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else {
                self.updateMessage("Model review paused", output)
                return
            }
            self.pendingAction = [command + "-apply"] + arguments + ["--fingerprint", fingerprint]
            let notice = command == "local-model-profile" && arguments.last == "enable" ?
                "Confirm the executable and installed models. Keep model tags fixed during inference. This permits bounded inference without repeated prompts. Prompts and results are journalled locally.\n\n" : ""
            self.presentUpdateReview("Review model policy", detail: notice + self.readablePolicy(value),
                                     button: "Apply review", action: #selector(self.confirmAction(_:)))
        }
    }

    @objc private func enableModels() { previewModel("local-model-profile", ["--profile-action", "enable"], "local_model_profile_review") }
    @objc private func disableModels() { previewModel("local-model-profile", ["--profile-action", "disable"], "local_model_profile_review") }
    @objc private func reconcileModel() { previewModel("local-model-reconcile", [], "local_model_reconciliation_review") }
    @objc private func enableProject() {
        let picker = NSOpenPanel()
        picker.message = "Choose the project evaluation specification"
        if #available(macOS 11, *) { picker.allowedContentTypes = [.json] }
        picker.begin { result in
            guard result == .OK, let file = picker.url else { return }
            self.previewModel("project-model-profile", ["--profile-action", "enable", "--project-spec", file.path], "project_model_native_review")
        }
    }
    @objc private func disableProject() {
        let alert = NSAlert()
        alert.messageText = "Project identifier to revoke"
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        alert.accessoryView = field
        alert.addButton(withTitle: "Review")
        alert.addButton(withTitle: "Cancel")
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 400, height: 90), styleMask: [.titled], backing: .buffered, defer: false)
        panel.center()
        panel.makeKeyAndOrderFront(nil)
        alert.beginSheetModal(for: panel) { response in
            panel.orderOut(nil)
            if response == .alertFirstButtonReturn {
                self.previewModel("project-model-profile", ["--profile-action", "disable", "--project-id", field.stringValue], "project_model_native_review")
            }
        }
    }

    private func refreshBridgeMenu() {
        menu.autoenablesItems = false
        menu.removeAllItems()
        menu.addItem(disabledItem("Local Executor Bridge v" + bridgeVersion + " · " + String(bridgeSourceCommit.prefix(12))))
        if let lastDecisionError { menu.addItem(disabledItem(lastDecisionError)) }
        if updateBusy { menu.addItem(disabledItem("Running bridge maintenance…")) }
        func add(_ title: String, _ action: Selector, enabled: Bool = true) {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            item.isEnabled = enabled
            menu.addItem(item)
        }
        for request in pendingRequests() {
            add("Review · " + short(request.explanation, 72), #selector(review(_:)))
            menu.items.last?.representedObject = request.request_id
        }
        let rules = menu.addItem(withTitle: "Permissions and Denials", action: nil, keyEquivalent: "")
        rules.submenu = savedPermissions()
        menu.addItem(.separator())
        add("Enroll Local Models…", #selector(enableModels), enabled: !updateBusy)
        add("Disable Local Models…", #selector(disableModels), enabled: !updateBusy)
        add("Reconcile Interrupted Inference…", #selector(reconcileModel), enabled: !updateBusy)
        add("Enroll Project Model…", #selector(enableProject), enabled: !updateBusy)
        add("Revoke Project Model…", #selector(disableProject), enabled: !updateBusy)
        menu.addItem(.separator())
        add("Check for Updates…", #selector(checkForUpdates), enabled: !updateBusy)
        add("Recover Interrupted Update…", #selector(reviewInterruptedUpdate), enabled: !updateBusy)
        if updateMode == "automatic" {
            add("Switch to Review Every Update", #selector(reviewEveryUpdate), enabled: !updateBusy)
        } else {
            add("Use Automatic Updates…", #selector(useAutomaticUpdates), enabled: !updateBusy)
        }
        menu.addItem(.separator())
        if cleanupMode == "automatic" {
            add("Turn Off Automatic Worktree Cleanup", #selector(disableCleanup), enabled: !updateBusy)
        } else {
            add("Enable Automatic Worktree Cleanup…", #selector(enableCleanup), enabled: !updateBusy)
        }
        if let cleanupStatus { menu.addItem(disabledItem(cleanupStatus)) }
        if let target = proposedUpdate() {
            let proposal = NSMenuItem(title: "Review Proposed Update " + String(target.prefix(12)) + "…",
                                      action: #selector(openProposedUpdate(_:)), keyEquivalent: "")
            proposal.target = self
            proposal.representedObject = target
            proposal.isEnabled = !updateBusy
            menu.addItem(proposal)
        }
        menu.addItem(.separator())
        add("About Local Executor Bridge", #selector(showAbout(_:)))
        add("Quit Local Executor Bridge Menu", #selector(quit(_:)), enabled: !updateBusy)
    }

    private func refresh() {
        if integratedMenu {
            refreshBridgeMenu()
            return
        }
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

let delegate = ApprovalController()
if CommandLine.arguments.dropFirst().elementsEqual(["--verify-bridge-menu"]) {
    guard delegate.verifiedUpdateInvocation([]) != nil else {
        fputs("Bridge menu controller identity verification failed\n", stderr)
        exit(3)
    }
    print("BRIDGE_MENU_VERIFIED " + (Bundle.main.infoDictionary?["BridgeSourceCommit"] as? String ?? ""))
    exit(0)
}
let app = NSApplication.shared
app.delegate = delegate
app.run()

