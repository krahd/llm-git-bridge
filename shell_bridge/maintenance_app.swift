import AppKit
import CryptoKit
import Foundation

import Darwin

// Verify the local operator-owned trust boundary, not merely a user-provided path.
private struct ReleaseIdentity {
    let home: URL
    let base: URL
    let commit: String
    let digest: String
    let python: String
    let root: String
    let state: String
    var plan: URL { home.appendingPathComponent("Library/Application Support/llm-git-bridge/operator-plans/" + commit + ".json") }
    var bundle: URL { base.appendingPathComponent("Local Executor Maintenance.app") }
    static let artifacts = [
        "bridge.py": "bridge_sha256", "workspace.py": "workspace_sha256",
        "workspace_retirement.py": "workspace_retirement_sha256",
        "approval_helper.py": "approval_helper_sha256", "trusted_operations.py": "trusted_operations_sha256",
        "bridge_mailbox_inspector.py": "bridge_mailbox_inspector_sha256", "ssh_pinned_helper.py": "ssh_pinned_helper_sha256",
        "conversation_workflows.py": "conversation_workflows_sha256", "v6_consolidate.py": "v6_consolidate_sha256",
        "operator_stage.py": "operator_stage_sha256",
        "operator_quiescence.py": "operator_quiescence_sha256",
        "operator_retirement.py": "operator_retirement_sha256",
        "Retire One Workspace.command": "retirement_launcher_sha256",
        "Local Executor Approval.app/Contents/Info.plist": "approval_app_info_sha256",
        "Local Executor Approval.app/Contents/MacOS/local-executor-approval": "approval_app_executable_sha256",
        "Local Executor Maintenance.app/Contents/Info.plist": "maintenance_app_info_sha256",
        "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance": "maintenance_app_executable_sha256",
        "launchagent.plist": "launchagent_plist_sha256"
    ]
    static func sha(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
    static func within(_ path: String, _ root: String) -> Bool {
        path == root || path.hasPrefix(root == "/" ? "/" : root + "/")
    }
    static func separate(_ a: String, _ b: String) -> Bool { !within(a,b) && !within(b,a) }
    static func hex(_ s: String, _ n: Int) -> Bool {
        s.count == n && s.range(of: "^[0-9a-f]+$", options: .regularExpression) != nil
    }
    // python.org Framework Python is root-owned and conventionally admin-writable.
    // Do not extend this exception to release files, arbitrary groups or other paths.
    static func trustedMode(_ path: String, owner: uid_t, group: gid_t, mode: mode_t,
                            system: Bool, privateFile: Bool = false) -> Bool {
        if privateFile { return (mode & 0o077) == 0 }
        if (mode & 0o022) == 0 { return true }
        return system && owner == 0 && (group == 0 || group == 80) &&
            (mode & 0o002) == 0 && within(path, "/Library/Frameworks/Python.framework")
    }
    // Match Python pathlib.resolve() using POSIX paths, not Foundation URL
    // standardisation (which can rewrite /private/var into /var).
    static func canonical(_ path: String) -> String? {
        guard path.hasPrefix("/"), let ptr = realpath(path, nil) else { return nil }
        defer { free(ptr) }
        return String(validatingUTF8: ptr)
    }
    static func dirs(_ url: URL, anchor: URL, system: Bool = false, privateLeaf: Bool = false,
                     report: (String) -> Void = { _ in }) -> Bool {
        let path = url.path
        let boundary = anchor.path
        guard within(path, boundary), canonical(path) == path else {
            report("Noncanonical or out-of-scope directory: " + path); return false
        }
        var node = path
        while true {
            var st = stat()
            guard lstat(node, &st) == 0, (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFDIR),
                  st.st_uid == getuid() || (system && st.st_uid == 0),
                  trustedMode(node, owner: st.st_uid, group: st.st_gid, mode: st.st_mode,
                              system: system, privateFile: privateLeaf && node == path) else {
                report("Directory ownership or mode rejected: " + node); return false
            }
            if node == boundary { return true }
            let parent = (node as NSString).deletingLastPathComponent
            guard !parent.isEmpty, parent != node else { return false }
            node = parent
        }
    }
    static func read(_ url: URL, anchor: URL, limit: Int, privateFile: Bool = false, system: Bool = false,
                     report: (String) -> Void = { _ in }) -> Data? {
        guard canonical(url.path) == url.path,
              dirs(url.deletingLastPathComponent(), anchor: anchor, system: system, report: report) else { report("Unsafe file path: " + url.path); return nil }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { report("Cannot open: " + url.path); return nil }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var st = stat()
        guard fstat(fd, &st) == 0, (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG),
              st.st_uid == getuid() || (system && st.st_uid == 0),
              trustedMode(url.path, owner: st.st_uid, group: st.st_gid, mode: st.st_mode,
                          system: system, privateFile: privateFile),
              (system || st.st_nlink == 1), st.st_size >= 0, st.st_size < Int64(limit) else {
            report("File ownership, mode, type, links or size rejected: " + url.path); return nil
        }
        var data = Data()
        do {
            while data.count < limit {
                guard let next = try handle.read(upToCount: min(65536, limit - data.count)), !next.isEmpty else { break }
                data.append(next)
            }
            return data.count == Int(st.st_size) && data.count < limit ? data : nil
        } catch { return nil }
    }
    static func json(_ data: Data) -> [String: Any]? {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
    static func plist(_ data: Data) -> [String: Any]? {
        (try? PropertyListSerialization.propertyList(from: data, options: [], format: nil)) as? [String: Any]
    }
    static func verify(home: URL, commit: String, pinned: String? = nil,
                       report: (String) -> Void = { _ in }) -> ReleaseIdentity? {
        guard hex(commit, 40) else { return nil }
        let base = home.appendingPathComponent(".local/share/local-executor-bridge-releases/" + commit)
        let cfgPath = home.appendingPathComponent(".config/local-executor-bridge-releases/" + commit + "/config.json")
        guard let bytes = read(base.appendingPathComponent("install-manifest.json"), anchor: home, limit: 65536, privateFile: true, report: report),
              let manifest = json(bytes), manifest["source_commit"] as? String == commit,
              pinned == nil || pinned == sha(bytes),
              let cfgBytes = read(cfgPath, anchor: home, limit: 65536, privateFile: true, report: report),
              manifest["config_sha256"] as? String == sha(cfgBytes), let cfg = json(cfgBytes),
              let root = cfg["allowed_root"] as? String, root.hasPrefix("/"),
              let state = cfg["state_dir"] as? String, state.hasPrefix("/"),
              canonical(root) == root,
              canonical(state) == state,
              separate(root, base.path), separate(root, cfgPath.deletingLastPathComponent().path),
              separate(root, state), separate(root, home.appendingPathComponent("Library/Application Support/llm-git-bridge").path) else { report("Release manifest, private configuration or root identity rejected"); return nil }
        var plists: [String: Data] = [:]
        for (relative, key) in artifacts {
            guard let expected = manifest[key] as? String, hex(expected, 64),
                  let data = read(base.appendingPathComponent(relative), anchor: home, limit: 64 * 1024 * 1024, report: report),
                  sha(data) == expected else { report("Artifact verification failed: " + relative); return nil }
            if relative.hasSuffix(".plist") { plists[relative] = data }
        }
        if manifest["local_model_sha256"] != nil || cfg["local_model_profile_schema"] != nil {
            guard let expected = manifest["local_model_sha256"] as? String, hex(expected, 64),
                  let data = read(base.appendingPathComponent("local_model.py"), anchor: home, limit: 1024 * 1024, report: report),
                  sha(data) == expected else { report("Local model artifact verification failed"); return nil }
        }
        let projectAssets = ["project_model_protocol", "project_model_profiles", "project_model_broker"]
        if projectAssets.contains(where: { manifest[$0 + "_sha256"] != nil }) {
            for name in projectAssets {
                guard let expected = manifest[name + "_sha256"] as? String, hex(expected, 64),
                      let data = read(base.appendingPathComponent(name + ".py"), anchor: home,
                                      limit: 1024 * 1024, report: report), sha(data) == expected else {
                    report("Project model artifact verification failed: " + name); return nil
                }
            }
        }
        // An opt-in application module installer must be bound to the
        // complete reviewed source set before native enrolment becomes visible.
        let moduleAssets = [
            "application_modules.py", "module_catalog.py", "module_permissions.py",
            "application_module_profiles.py", "application_module_native.py",
            "application_module_dispatch.py", "browser_visual.py",
            "browser_visual_worker.mjs", "blender_inspection.py",
            "blender_edit.py", "mail_fixture.py"
        ]
        if moduleAssets.contains(where: { manifest[$0.replacingOccurrences(of: ".", with: "_") + "_sha256"] != nil }) {
            for file in moduleAssets {
                let key = file.replacingOccurrences(of: ".", with: "_") + "_sha256"
                guard let digest = manifest[key] as? String, hex(digest, 64),
                      let bytes = read(base.appendingPathComponent(file), anchor: home,
                                       limit: 1024 * 1024, report: report), sha(bytes) == digest else {
                    report("Application-module release identity could not be verified: " + file)
                    return nil
                }
            }
        }
        guard let infoBytes = plists["Local Executor Maintenance.app/Contents/Info.plist"],
              let info = plist(infoBytes), let launchBytes = plists["launchagent.plist"], let launch = plist(launchBytes),
              let python = manifest["maintenance_python_path"] as? String, python.hasPrefix("/"),
              separate(root, python), FileManager.default.isExecutableFile(atPath: python),
              let runtime = read(URL(fileURLWithPath: python), anchor: URL(fileURLWithPath: "/"), limit: 128 * 1024 * 1024, system: true, report: report),
              manifest["maintenance_python_sha256"] as? String == sha(runtime),
              let args = launch["ProgramArguments"] as? [String], args.count == 5,
              canonical(args[0]) == python,
              Array(args.dropFirst()) == [base.appendingPathComponent("bridge.py").path, "daemon", "--config", cfgPath.path],
              launch["Label"] as? String == "net.laurenzo.local-executor-bridge" else { report("Interpreter digest or LaunchAgent identity rejected"); return nil }
        let fixed = [
            "CFBundleIdentifier": "net.laurenzo.local-executor-maintenance." + commit,
            "MaintenanceSourceCommit": commit, "MaintenancePythonPath": python,
            "MaintenanceControllerPath": base.appendingPathComponent("v6_consolidate.py").path,
            "MaintenanceStagePath": base.appendingPathComponent("operator_stage.py").path,
            "MaintenanceQuiescencePath": base.appendingPathComponent("operator_quiescence.py").path,
            "MaintenanceWorkflowPath": base.appendingPathComponent("conversation_workflows.py").path,
            "MaintenanceWorkspacePath": base.appendingPathComponent("workspace.py").path,
            "MaintenanceStateDir": state, "MaintenanceAllowedRoot": root
        ]
        guard fixed.allSatisfy({ info[$0.key] as? String == $0.value }) else { report("Maintenance bundle metadata mismatch"); return nil }
        return ReleaseIdentity(home: home, base: base, commit: commit, digest: sha(bytes), python: python, root: root, state: state)
    }
    static func currentBundle(report: (String) -> Void) -> ReleaseIdentity? {
        guard let homePath = canonical(NSHomeDirectory()) else {
            report("Cannot resolve operator home"); return nil
        }
        let home = URL(fileURLWithPath: homePath, isDirectory: true)
        guard let commit = Bundle.main.infoDictionary?["MaintenanceSourceCommit"] as? String,
              let verified = verify(home: home, commit: commit, report: report),
              canonical(Bundle.main.bundleURL.path) == verified.bundle.path,
              Bundle.main.bundleIdentifier == "net.laurenzo.local-executor-maintenance." + commit else {
            report("Operator application bundle or release identity rejected")
            return nil
        }
        return verified
    }
    func reverified() -> Bool { Self.verify(home: home, commit: commit, pinned: digest) != nil }
    // Open-document events are advisory, never approval.
    // The older stage-only app opens a candidate without arguments. Use
    // its local health snapshot solely as a hint to open a review, never
    // as owner/activation evidence. The controller rechecks actual state.
    func hasOtherInstalledReleaseHint() -> Bool {
        guard let data = Self.read(URL(fileURLWithPath: state).appendingPathComponent("health.json"),
                                   anchor: home, limit: 1 << 20),
              let health = Self.json(data),
              health["kind"] as? String == "shell_bridge_health",
              health["build_code_integrity"] as? String == "matches_manifest",
              let installed = health["build_source_commit"] as? String,
              Self.hex(installed, 40), installed != commit else { return false }
        return planBytes() != nil
    }
    func acceptsUpdatePlan(_ urls: [URL]) -> Bool {
        guard urls.count == 1, let url = urls.first, url.isFileURL,
              url.host == nil || url.host == "",
              url.query == nil, url.fragment == nil,
              url.path == plan.path, Self.canonical(url.path) == plan.path else { return false }
        return reverified() && planBytes() != nil
    }
    func planBytes() -> Data? {
        guard Self.dirs(plan.deletingLastPathComponent(), anchor: home, privateLeaf: true),
              let bytes = Self.read(plan, anchor: home, limit: 64000, privateFile: true),
              let value = Self.json(bytes), value["release_commit"] as? String == commit,
              value["release_dir"] as? String == base.path, value["state_dir"] as? String == state,
              value["keeper_label"] as? String == "net.laurenzo.local-executor-bridge" else { return nil }
        return bytes
    }
}


/// Independent operator UI. It never reads the bridge mailbox and never
/// installs a second LaunchAgent. The guarded v6 controller retains authority.
final class MaintenanceController: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var release: ReleaseIdentity!
    private var window: NSWindow!
    private var output: NSTextView!
    private var busy = false
    private var currentPlan: URL?
    private var pendingUpdateURLs: [URL]?
    private var consumedUpdateHandoff = false

    private var python: String { release.python }
    private var controller: String { release.base.appendingPathComponent("v6_consolidate.py").path }
    private var stageScript: String { release.base.appendingPathComponent("operator_stage.py").path }
    private var quiescenceScript: String { release.base.appendingPathComponent("operator_quiescence.py").path }
    private var workspace: String { release.base.appendingPathComponent("workspace.py").path }
    private var retirement: String { release.base.appendingPathComponent("operator_retirement.py").path }
    private var state: String { release.state }
    private var root: String { release.root }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        var diagnostics: [String] = []
        guard let verified = ReleaseIdentity.currentBundle(report: { diagnostics.append($0) }) else {
            let alert = NSAlert()
            alert.messageText = "HOLD: unverified operator application or release"
            alert.informativeText = diagnostics.joined(separator: "\n")
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        release = verified
        if verified.planBytes() != nil { currentPlan = verified.plan }
        window = NSWindow(contentRect: NSRect(x: 200, y: 180, width: 850, height: 655),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.delegate = self
        window.title = "Local Executor Maintenance — " + String(verified.commit.prefix(7))
        window.minSize = NSSize(width: 850, height: 525)
        let content = NSView(frame: window.contentView!.bounds)
        content.autoresizingMask = [.width, .height]
        window.contentView = content

        let explanation = NSTextField(labelWithString:
            "Runs locally after your explicit review. No mailbox requests, daemon self-upgrade or automatic deletion.")
        explanation.frame = NSRect(x: 22, y: 593, width: 800, height: 25)
        explanation.autoresizingMask = [.width, .minYMargin]
        content.addSubview(explanation)

        let actions: [(String, Selector)] = [
            ("Update Bridge", #selector(updateBridge)),
            ("Prepare and migrate release", #selector(prepareAndMigrate)),
            ("Read-only census", #selector(census)),
            ("Stage canonical GitHub release", #selector(stageRelease)),
            ("Qualify release on Mac", #selector(qualifyRelease)),
            ("Review upgrade plan", #selector(choosePlan)),
            ("Migrate reviewed release", #selector(migrate)),
            ("Verify installed owner", #selector(verify)),
            ("Review rollback", #selector(rollback)),
            ("Review worktree candidates", #selector(candidates)),
            ("Review exact worktree retirement", #selector(retirementReview)),
            ("Review recovery permissions", #selector(recoveryPermissions)),
            ("Keep in Applications", #selector(keepInApplications)),
            ("Local model policy", #selector(localModelPolicy)),
            ("Review maintenance pause", #selector(pauseMaintenance)),
            ("Cancel hold / restore service", #selector(resumeMaintenance)),
            ("Review proposed update", #selector(reviewLatestProposal)),
            ("Reconcile interrupted upgrade", #selector(reconcileUpgrade)),
            ("Project model policy", #selector(projectModelPolicy)),
            ("Application modules", #selector(applicationModules))
        ]
        for (i, item) in actions.enumerated() {
            let button = NSButton(title: item.0, target: self, action: item.1)
            button.bezelStyle = .rounded
            let col = i % 3, row = i / 3
            button.frame = NSRect(x: 22 + col * 270, y: 548 - row * 38,
                                  width: 255, height: 32)
            button.autoresizingMask = [.minYMargin]
            content.addSubview(button)
        }

        let scroll = NSScrollView(frame: NSRect(x: 22, y: 22, width: 805, height: 285))
        scroll.autoresizingMask = [.width, .height]
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        output = NSTextView(frame: scroll.bounds)
        output.isEditable = false
        output.isSelectable = true
        output.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
        scroll.documentView = output
        content.addSubview(scroll)
        append("Operator-only controller. Actions start only after an explicit local click.\n")
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        let entry = verified.home.appendingPathComponent("Applications/Local Executor Maintenance.app")
        if ReleaseIdentity.canonical(entry.path) != verified.bundle.path {
            append("Prepare and migrate release includes updating the single persistent Applications entry.")
        }
        let earlyHandoff = pendingUpdateURLs
        pendingUpdateURLs = nil
        if CommandLine.arguments.count == 3,
           CommandLine.arguments[1] == "--review-update-proposal",
           ReleaseIdentity.hex(CommandLine.arguments[2], 40) {
            let target = CommandLine.arguments[2]
            if earlyHandoff != nil {
                append("HOLD: competing update entry events; use Update Bridge to review explicitly.")
            } else {
                DispatchQueue.main.async { self.reviewProposedUpdate(expectedCommit: target) }
            }
        } else if let earlyHandoff {
            DispatchQueue.main.async { self.continueStagedUpdate(earlyHandoff) }
        } else if CommandLine.arguments.count == 1, verified.hasOtherInstalledReleaseHint() {
            // Initial upgrade from an older Maintenance app: a verified
            // inert candidate may automatically open preparation review.
            // Never auto-run it on the basis of an advisory health record.
            DispatchQueue.main.async {
                guard !self.consumedUpdateHandoff, !self.busy, NSApp.modalWindow == nil else { return }
                self.continueStagedUpdate([verified.plan], stagedOnly: true)
            }
        }
    }

    // Use an exact-plan open-document event, not a launch argument that
    // may disappear when the candidate is already running.
    func application(_ application: NSApplication, open urls: [URL]) {
        if release == nil || output == nil {
            pendingUpdateURLs = pendingUpdateURLs == nil ? urls : []
            return
        }
        continueStagedUpdate(urls)
    }

    private func continueStagedUpdate(_ urls: [URL], locallyInitiated: Bool = false,
                                      stagedOnly: Bool = false) {
        guard !busy, NSApp.modalWindow == nil, (locallyInitiated || !consumedUpdateHandoff),
              release.acceptsUpdatePlan(urls) else {
            append("HOLD: update handoff refused, duplicate or busy; no action taken.")
            return
        }
        consumedUpdateHandoff = true
        currentPlan = release.plan
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        // Start the existing preparation review, never its approval.
        prepareReviewedJourney(stagedOnly: stagedOnly)
    }

    // Closing an idle window must terminate this release's UI, not leave a
    // stale Dock/process entry. Never interrupt an in-flight controller action.
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if busy { append("An operator action is running; the window cannot close yet.") }
        return !busy
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return !busy
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if busy {
            append("An operator action is running; quitting is refused.")
            return .terminateCancel
        }
        return .terminateNow
    }

    private func append(_ text: String) {
        DispatchQueue.main.async {
            self.output.string = String((self.output.string + text + "\n").suffix(2_100_000))
            self.output.scrollToEndOfDocument(nil)
        }
    }

    private func process(_ script: String, _ arguments: [String],
                         completion: ((Int32, String) -> Void)? = nil) {
        guard !busy else { append("Another operator action is still running."); return }
        guard release.reverified(), [controller, stageScript, workspace, quiescenceScript, retirement].contains(script), !arguments.isEmpty else {
            append("HOLD: installed operator paths are invalid.")
            return
        }
        busy = true
        let launcher = "import runpy,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent)); sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        let invocation = ["-I", "-S", "-B", "-c", launcher, script] + arguments
        append("Executing reviewed local operation: " + arguments.first! + "\n")
        DispatchQueue.global(qos: .userInitiated).async {
            let (status, message) = runControllerProcess(
                executable: URL(fileURLWithPath: self.python), arguments: invocation,
                directory: self.release.base, home: NSHomeDirectory())
            DispatchQueue.main.async {
                self.busy = false
                self.append("Exit code: \(status)\n" + message)
                completion?(status, message)
            }
        }
    }

    @objc private func census() {
        process(controller, ["census"])
    }

    @objc private func reconcileUpgrade() {
        let args = ["--expected", release.commit]
        process(stageScript, ["upgrade-reconcile-preview"] + args) { code, report in
            guard code == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "upgrade_reconciliation",
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no independently provable upgrade reconciliation; preserve evidence.")
                return
            }
            guard self.review("Reconcile this exact interrupted upgrade?", report) else { return }
            self.process(self.stageScript, ["upgrade-reconcile-reviewed"] + args + ["--fingerprint", fingerprint])
        }
    }

    @objc private func reviewLatestProposal() { reviewProposedUpdate(expectedCommit: nil) }

    private func reviewProposedUpdate(expectedCommit: String?) {
        var arguments = ["preview-update-proposal"]
        if let expectedCommit { arguments += ["--expected", expectedCommit] }
        process(stageScript, arguments) { status, report in
            guard status == 0, let bytes = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(bytes),
                  value["kind"] as? String == "verified_update_proposal",
                  value["current_commit"] as? String == self.release.commit,
                  value["service_changes"] as? Bool == false,
                  let target = value["target_commit"] as? String,
                  ReleaseIdentity.hex(target, 40),
                  expectedCommit == nil || expectedCommit == target else {
                self.append("HOLD: no currently eligible advisory update proposal.")
                return
            }
            self.append("Verified advisory proposal; no production changes have been authorised.")
            self.stageExactRelease(expectedCommit: target, continueUpgrade: true)
        }
    }

    @objc private func updateBridge() {
        stageExactRelease(expectedCommit: nil, continueUpgrade: true)
    }

    @objc private func stageRelease() { stageExactRelease(expectedCommit: nil) }

    private func stageExactRelease(expectedCommit: String?, continueUpgrade: Bool = false) {
        process(stageScript, ["preview"]) { code, response in
            guard code == 0,
                  let data = response.data(using: .utf8),
                  let preview = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let commit = preview["source_commit"] as? String,
                  commit.count == 40,
                  expectedCommit == nil || expectedCommit == commit,
                  let releaseDir = preview["release_dir"] as? String else {
                self.append("HOLD: no verified source-stage preview.")
                return
            }
            let existing = preview["already_staged"] as? Bool == true
            let description =
                "GitHub source revision: " + commit +
                "\nRelease: " + releaseDir +
                (existing ? "\nReopen the already verified inert release." :
                            "\nCreate an inert release, with fixed conversation workflows.") +
                "\nThe live daemon will NOT be changed or restarted."
            if self.review(existing ? "Open exact reviewed release?" : "Stage exact reviewed release?", description) {
                self.process(self.stageScript, [existing ? "open-staged" : "stage", "--expected", commit]) { status, result in
                    guard status == 0,
                          let bytes = result.data(using: .utf8),
                          let staged = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                          staged["status"] as? String == "staged_verified",
                          staged["commit"] as? String == commit,
                          let path = staged["plan_path"] as? String else {
                        self.append("HOLD: no verified staging result; inspect state before retry.")
                        return
                    }
                    guard let candidate = ReleaseIdentity.verify(home: self.release.home, commit: commit),
                          candidate.root == self.release.root, candidate.state == self.release.state,
                          path == candidate.plan.path, candidate.planBytes() != nil else {
                        self.append("HOLD: staged candidate identity failed.")
                        return
                    }
                    self.append("Inert release staged. Opening independently verified maintenance app.")
                    if candidate.commit == self.release.commit {
                        self.append("This verified release is already open.")
                        if continueUpgrade { self.continueStagedUpdate([candidate.plan], locallyInitiated: true) }
                        return
                    }
                    let configuration = NSWorkspace.OpenConfiguration()
                    configuration.addsToRecentItems = false
                    let completed: (NSRunningApplication?, Error?) -> Void = { opened, error in
                        DispatchQueue.main.async {
                            guard error == nil, let opened = opened,
                                  opened.processIdentifier != ProcessInfo.processInfo.processIdentifier,
                                  opened.bundleIdentifier == "net.laurenzo.local-executor-maintenance." + candidate.commit,
                                  let bundle = opened.bundleURL,
                                  ReleaseIdentity.canonical(bundle.path) == candidate.bundle.path else {
                                self.append("HOLD: exact candidate application did not open; keep this window.")
                                return
                            }
                            // Launch acknowledgement is not evidence of handoff
                            // delivery, preparation or activation.
                            if !self.busy { NSApp.terminate(nil) }
                        }
                    }
                    if continueUpgrade {
                        NSWorkspace.shared.open([candidate.plan], withApplicationAt: candidate.bundle,
                                                configuration: configuration, completionHandler: completed)
                    } else {
                        NSWorkspace.shared.openApplication(at: candidate.bundle,
                                                           configuration: configuration, completionHandler: completed)
                    }
                }
            }
        }
    }

    private func chooseFile(directory: Bool) -> URL? {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = directory
        panel.canChooseFiles = !directory
        panel.allowsMultipleSelection = false
        panel.message = directory ? "Select one Git repository for read-only lifecycle review" :
                                    "Select a previously reviewed operator-owned upgrade plan JSON"
        return panel.runModal() == .OK ? panel.url : nil
    }

    private func review(_ heading: String, _ text: String) -> Bool {
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 780, height: 560),
                            styleMask: [.titled], backing: .buffered, defer: false)
        panel.title = heading
        let scroll = NSScrollView(frame: NSRect(x: 16, y: 68, width: 748, height: 476))
        scroll.hasVerticalScroller = true
        let view = NSTextView(frame: scroll.bounds)
        view.isEditable = false
        view.isSelectable = true
        view.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        view.string = text
        scroll.documentView = view
        let decision = ReviewDecision()
        let cancel = NSButton(title: "Cancel", target: decision, action: #selector(ReviewDecision.cancel(_:)))
        cancel.frame = NSRect(x: 460, y: 16, width: 130, height: 36)
        cancel.keyEquivalent = "\u{1b}"
        let allow = ClickOnlyApprovalButton(frame: NSRect(x: 600, y: 16, width: 164, height: 36))
        allow.title = "Approve once"
        allow.bezelStyle = .rounded
        allow.target = decision
        allow.action = #selector(ReviewDecision.approve(_:))
        allow.keyEquivalent = ""
        panel.contentView?.addSubview(scroll)
        panel.contentView?.addSubview(cancel)
        panel.contentView?.addSubview(allow)
        panel.center()
        panel.makeKeyAndOrderFront(nil)
        NSApp.runModal(for: panel)
        panel.orderOut(nil)
        return decision.approved
    }

    @objc private func localModelPolicy() {
        let choice = NSAlert()
        choice.messageText = "Local model capability"
        choice.informativeText = "Review exact installed local models and bounded inference policy, or disable future model requests. No model is downloaded or removed."
        choice.addButton(withTitle: "Review enrolment")
        choice.addButton(withTitle: "Review disable")
        choice.addButton(withTitle: "Reconcile interrupted run")
        choice.addButton(withTitle: "Cancel")
        let selection = choice.runModal()
        if selection == .alertThirdButtonReturn { reconcileLocalModel(); return }
        guard selection == .alertFirstButtonReturn || selection == .alertSecondButtonReturn else { return }
        let action = selection == .alertFirstButtonReturn ? "enable" : "disable"
        let args = ["--profile-action", action]
        process(stageScript, ["local-model-profile-preview"] + args) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "local_model_profile_review",
                  value["action"] as? String == action,
                  value["release_commit"] as? String == self.release.commit,
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no verified local-model profile review.")
                return
            }
            let explanation = action == "enable" ?
                "The exact local Ollama listener and disabled cloud policy were checked. Confirm the reviewed executable and that model tags will not be modified during inference. This authorises bounded text and multi-role chat messages (including JSON format and explicitly bounded temperature) for the listed models without repeated clicks. Prompts and results use the private bridge journal." :
                "Disable future admissions. Existing admitted operations may finish; no model is removed."
            guard self.review("Apply exact local-model policy?", explanation + "\n\n" + report) else { return }
            self.process(self.stageScript, ["local-model-profile-apply"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let bytes = response.data(using: .utf8),
                      let applied = ReleaseIdentity.json(bytes),
                      applied["status"] as? String == "local_model_profile_verified",
                      applied["action"] as? String == action else {
                    self.append("HOLD: profile application requires reconciliation; do not retry blindly.")
                    return
                }
                self.append("Local-model policy verified. The bridge will advertise only the current enrolled policy.")
            }
        }
    }

    @objc private func applicationModules() {
        let choice = NSAlert()
        choice.messageText = "Reviewed application-module enrolment"
        choice.informativeText = "Enable or revoke only the built-in synthetic-mail test profile. This grants no real mail, browser, Blender, network or host access. Production modules require separately qualified workers and service identity."
        choice.addButton(withTitle: "Review synthetic enrolment")
        choice.addButton(withTitle: "Review revocation")
        choice.addButton(withTitle: "Cancel")
        let selection = choice.runModal()
        let action: String
        if selection == .alertFirstButtonReturn { action = "enable" }
        else if selection == .alertSecondButtonReturn { action = "disable" }
        else { return }
        let args = ["--profile-action", action]
        process(stageScript, ["application-module-profile-preview"] + args) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "application_module_native_review",
                  value["release_commit"] as? String == self.release.commit,
                  value["action"] as? String == action,
                  value["profile_id"] as? String == "synthetic-mail",
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no verified application module profile review.")
                return
            }
            guard self.review("Apply exact synthetic application module policy?", report) else { return }
            self.process(self.stageScript, ["application-module-profile-apply"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let bytes = response.data(using: .utf8),
                      let applied = ReleaseIdentity.json(bytes),
                      applied["status"] as? String == "application_module_profile_verified",
                      applied["action"] as? String == action,
                      applied["profile_id"] as? String == "synthetic-mail" else {
                    self.append("HOLD: native module review could not be verified; reconcile before retry.")
                    return
                }
                self.append("Synthetic module policy verified; existing request journals were preserved.")
            }
        }
    }

    @objc private func projectModelPolicy() {
        let choice = NSAlert()
        choice.messageText = "Offline project model evaluation"
        choice.informativeText = "Enrol an exact bundle specification or revoke a project. Reviewed driver bytes, runtime, source identity, model and budgets are pinned. No raw-shell network access."
        choice.addButton(withTitle: "Review enrolment")
        choice.addButton(withTitle: "Review revocation")
        choice.addButton(withTitle: "Cancel")
        let selection = choice.runModal()
        var args: [String]
        if selection == .alertFirstButtonReturn {
            let panel = NSOpenPanel()
            panel.canChooseFiles = true
            panel.canChooseDirectories = false
            panel.allowsMultipleSelection = false
            panel.directoryURL = URL(fileURLWithPath: release.root)
            panel.allowedFileTypes = ["json"]
            panel.message = "Choose the exact project evaluation bundle specification"
            guard panel.runModal() == .OK, let url = panel.url else { return }
            args = ["--profile-action", "enable", "--project-spec", url.path]
        } else if selection == .alertSecondButtonReturn {
            let alert = NSAlert()
            alert.messageText = "Exact project identifier to revoke"
            let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
            alert.accessoryView = field
            alert.addButton(withTitle: "Review")
            alert.addButton(withTitle: "Cancel")
            guard alert.runModal() == .alertFirstButtonReturn else { return }
            args = ["--profile-action", "disable", "--project-id", field.stringValue]
        } else { return }
        process(stageScript, ["project-model-profile-preview"] + args) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "project_model_native_review",
                  value["release_commit"] as? String == self.release.commit,
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no verified project profile review."); return
            }
            guard self.review("Apply exact project model policy?", report) else { return }
            self.process(self.stageScript, ["project-model-profile-apply"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let bytes = response.data(using: .utf8),
                      let applied = ReleaseIdentity.json(bytes),
                      applied["status"] as? String == "project_model_profile_verified" else {
                    self.append("HOLD: project profile application requires reconciliation."); return
                }
                self.append("Project model policy verified. Existing journals are preserved.")
            }
        }
    }

    private func reconcileLocalModel() {
        process(stageScript, ["local-model-reconcile-preview"]) { status, report in
            guard status == 0, let bytes = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(bytes),
                  value["kind"] as? String == "local_model_reconciliation_review",
                  value["release_commit"] as? String == self.release.commit,
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no proven terminal completion or independently restarted idle Ollama service. Preserve the attempt.")
                return
            }
            guard self.review("Release the exact model admission hold?", report) else { return }
            self.process(self.stageScript, ["local-model-reconcile-apply", "--fingerprint", fingerprint]) { code, response in
                guard code == 0, let data = response.data(using: .utf8),
                      let applied = ReleaseIdentity.json(data),
                      applied["status"] as? String == "local_model_reconciled",
                      applied["history_preserved"] as? Bool == true,
                      applied["replayed"] as? Bool == false else {
                    self.append("HOLD: incomplete reconciliation; inspect evidence before retry.")
                    return
                }
                self.append("Model admission hold released. Original inference was not replayed.")
            }
        }
    }

    @objc private func choosePlan() {
        guard release.reverified(), let data = release.planBytes(),
              let rendered = String(data: data, encoding: .utf8) else {
            append("HOLD: exact private staged plan unavailable.")
            return
        }
        if review("Select this exact operator plan?", rendered) {
            currentPlan = release.plan
            append("Selected exact release plan: " + release.plan.path)
        }
    }

    private func runWithFreshCensus(_ trustedController: String,
                                    _ trustedStage: String, commit: String) {
        guard let selectedPlan = currentPlan else {
            append("Review an operator plan first."); return
        }
        process(trustedController, ["census"]) { code, text in
            guard code == 0, let data = text.data(using: .utf8),
                  let report = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let fingerprint = report["fingerprint"] as? String,
                  fingerprint.count == 64 else {
                self.append("HOLD: census did not establish a verified fingerprint.")
                return
            }
            let plan = selectedPlan.path
            guard selectedPlan == self.release.plan, let data = self.release.planBytes(),
                  let exactPlan = String(data: data, encoding: .utf8) else {
                self.append("HOLD: reviewed plan is no longer readable.")
                return
            }
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            self.append("Selected operator plan: " + plan)
            if self.review("Execute high-impact operator action?",
                           "Exact operator plan:\n" + exactPlan +
                           "\nExact census:\n" + text + "\nCensus fingerprint: " + fingerprint +
                           "\nThe existing controller will independently recheck all state.") {
                self.process(trustedStage, ["migrate-reviewed", "--expected", commit,
                    "--plan", plan, "--plan-sha256", digest, "--fingerprint", fingerprint])
            }
        }
    }

    private func selectedReleaseCommit() -> String? {
        guard currentPlan == release.plan, release.reverified(), release.planBytes() != nil else { return nil }
        return release.commit
    }

    private func verifiedReleaseArtifact(_ relative: String, _ digestKey: String,
                                         expectedCommit: String) -> String? {
        guard expectedCommit == release.commit, release.reverified(),
              ReleaseIdentity.artifacts[relative] == digestKey else { return nil }
        return release.base.appendingPathComponent(relative).path
    }

    @objc private func prepareAndMigrate() { prepareReviewedJourney(stagedOnly: false) }

    private func prepareReviewedJourney(stagedOnly: Bool) {
        guard let commit = selectedReleaseCommit(), let plan = currentPlan,
              let bytes = release.planBytes(),
              let exactPlan = String(data: bytes, encoding: .utf8) else {
            append("HOLD: exact verified plan unavailable.")
            return
        }
        let digest = ReleaseIdentity.sha(bytes)
        let args = ["--expected", commit, "--plan", plan.path, "--plan-sha256", digest]
        process(stageScript, ["prepare-preview"] + args) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "maintenance_preparation",
                  value["commit"] as? String == commit,
                  value["service_changes"] as? Bool == false,
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("HOLD: no verified preparation review.")
                return
            }
            if stagedOnly {
                guard value["already_installed"] as? Bool == false else {
                    self.append("No staged upgrade to prepare automatically.")
                    return
                }
            }
            let description = "Exact plan:\n" + exactPlan + "\nReviewed preparation:\n" + report +
                "\nQualification, recovery directory and Applications entry are handled together." +
                "\nNo service changes. Any later cutover requires a separate fresh census review."
            guard self.review("Prepare exact verified release?", description) else { return }
            self.process(self.stageScript, ["prepare-reviewed"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let result = response.data(using: .utf8),
                      let prepared = ReleaseIdentity.json(result),
                      prepared["status"] as? String == "prepared_verified",
                      prepared["commit"] as? String == commit,
                      prepared["applications_verified"] as? Bool == true,
                      prepared["recovery_history_reconciled"] as? Bool == true,
                      prepared["service_changes"] as? Bool == false,
                      let alreadyInstalled = prepared["already_installed"] as? Bool,
                      self.release.planBytes() == bytes else {
                    self.append("HOLD: preparation incomplete or changed; reconcile before migration.")
                    return
                }
                self.append("Exact release prepared and qualified; recovery and Applications entry verified.")
                if alreadyInstalled {
                    self.verify()
                } else {
                    self.migrate()
                }
            }
        }
    }

    @objc private func qualifyRelease() {
        guard let plan = currentPlan, let commit = selectedReleaseCommit(),
              let data = release.planBytes(),
              let exactPlan = String(data: data, encoding: .utf8),
              let trustedStage = verifiedReleaseArtifact(
                "operator_stage.py", "operator_stage_sha256", expectedCommit: commit) else {
            append("HOLD: first select an exact reviewed, manifest-verified release plan.")
            return
        }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        let description = "Run fixed source checks and both direct Python suites on this Mac.\n" +
                          "Expected canonical commit: " + commit +
                          "\nExact operator plan:\n" + exactPlan
        guard review("Qualify this exact release on Mac?", description) else { return }
        process(trustedStage, ["qualify-reviewed", "--expected", commit,
                               "--plan", plan.path, "--plan-sha256", digest]) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  value["status"] as? String == "qualified_verified",
                  let identity = value["identity"] as? [String: Any],
                  identity["source_commit"] as? String == commit else {
                self.append("HOLD: no verified direct Mac qualification.")
                return
            }
            self.append("Mac qualification recorded for exact source and staged runtime: " + commit)
        }
    }

    @objc private func migrate() {
        guard currentPlan != nil, let commit = selectedReleaseCommit() else {
            append("No valid operator release plan selected."); return
        }
        guard let trustedController = verifiedReleaseArtifact(
                "v6_consolidate.py", "v6_consolidate_sha256", expectedCommit: commit),
              let trustedStage = verifiedReleaseArtifact(
                "operator_stage.py", "operator_stage_sha256", expectedCommit: commit) else {
            append("HOLD: staged migration controller differs from exact release manifest.")
            return
        }
        guard let plan = currentPlan, let bytes = release.planBytes() else {
            append("HOLD: exact activation plan unavailable."); return
        }
        let digest = ReleaseIdentity.sha(bytes)
        let args = ["--expected", commit, "--plan", plan.path, "--plan-sha256", digest]
        process(trustedStage, ["activation-preview"] + args) { code, report in
            guard code == 0, let data = report.data(using: .utf8),
                  let value = ReleaseIdentity.json(data),
                  value["kind"] as? String == "maintenance_activation",
                  value["commit"] as? String == commit,
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64),
                  let supported = value["drain_supported"] as? Bool else {
                self.append("HOLD: no exact independently verified activation review.")
                return
            }
            if !supported {
                guard self.review("Review initial legacy cutover policy?", report) else { return }
                self.runWithFreshCensus(trustedController, trustedStage, commit: commit)
                return
            }
            guard self.review("Activate this exact qualified release?", report) else { return }
            self.process(trustedStage, ["activation-reviewed"] + args + ["--fingerprint", fingerprint]) { status, response in
                guard status == 0 else {
                    self.append("HOLD: activation incomplete; preserve the intent and admission marker. Do not retry.")
                    return
                }
                self.append("Independent activation controller completed. Verify installed owner and canary.")
            }
        }
    }

    @objc private func verify() {
        guard let plan = currentPlan, let commit = selectedReleaseCommit(),
              let data = release.planBytes() else { append("No reviewed plan selected."); return }
        let digest = ReleaseIdentity.sha(data)
        process(stageScript, ["verify-reviewed", "--expected", commit,
                              "--plan", plan.path, "--plan-sha256", digest])
    }

    @objc private func pauseMaintenance() { reviewQuiescence("pause") }
    @objc private func resumeMaintenance() { reviewQuiescence("resume") }

    private func reviewQuiescence(_ action: String) {
        guard let commit = selectedReleaseCommit(), let data = release.planBytes() else {
            append("HOLD: select the exact installed, directly qualified release plan first.")
            return
        }
        let args = ["--action", action, "--expected", commit, "--plan", release.plan.path,
                    "--plan-sha256", ReleaseIdentity.sha(data)]
        process(quiescenceScript, ["preview"] + args) { status, report in
            guard status == 0, let bytes = report.data(using: .utf8),
                  let value = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  value["kind"] as? String == "operator_quiescence_review",
                  value["source_commit"] as? String == commit,
                  value["action"] as? String == action,
                  let step = value["step"] as? String,
                  (action == "pause" ? ["hold", "stop"] : ["bootstrap", "release"]).contains(step),
                  let fingerprint = value["fingerprint"] as? String,
                  ReleaseIdentity.hex(fingerprint, 64) else {
                self.append("No actionable pause/resume review. Preserve any existing hold; inspect the diagnostic above.")
                return
            }
            let heading = step == "hold" ? "Drain admitted work without interruption?" :
                step == "stop" ? "Pause the exact drained keeper?" :
                step == "bootstrap" ? "Restore the exact registered keeper?" :
                "Release this exact admission hold?"
            guard self.review(heading, report) else { return }
            self.process(self.quiescenceScript, ["apply"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let data = response.data(using: .utf8),
                      let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let state = result["status"] as? String else {
                    self.append("HOLD: effect may be incomplete; inspect pause/resume again, never repeat an uncertain launchctl action.")
                    return
                }
                if state == "hold_created" {
                    self.append("Admission hold recorded. Existing work continues. Review maintenance pause again after drainage.")
                } else if state == "stopped" {
                    self.append("Keeper stopped with its hold retained. Restore it using Cancel hold / restore service.")
                } else if state == "resumed" {
                    self.append("Exact keeper verified with open admission.")
                } else {
                    self.append("HOLD: unexpected controller result; reconcile locally.")
                }
            }
        }
    }

    @objc private func keepInApplications() {
        guard let data = release.planBytes() else {
            append("HOLD: this release has no verified plan."); return
        }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        let args = ["--expected", release.commit, "--plan", release.plan.path, "--plan-sha256", digest]
        process(stageScript, ["applications-entry-preview"] + args) { status, report in
            guard status == 0, let bytes = report.data(using: .utf8),
                  let value = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  value["kind"] as? String == "maintenance_applications_entry",
                  let fingerprint = value["fingerprint"] as? String,
                  fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else {
                self.append("HOLD: no verified Applications entry review."); return
            }
            if value["already_current"] as? Bool == true {
                self.append("Local Executor Maintenance is already available in Applications.")
                return
            }
            guard self.review("Keep this verified release in Applications?", report) else { return }
            self.process(self.stageScript, ["applications-entry-install"] + args + ["--fingerprint", fingerprint]) { code, response in
                guard code == 0, let bytes = response.data(using: .utf8),
                      let value = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                      value["status"] as? String == "applications_entry_verified",
                      value["commit"] as? String == self.release.commit else {
                    self.append("HOLD: Applications entry was not verified."); return
                }
                self.append("Launch Local Executor Maintenance from Applications; no release-directory navigation needed.")
            }
        }
    }

    @objc private func recoveryPermissions() {
        guard let commit = selectedReleaseCommit(), let data = release.planBytes() else {
            append("HOLD: select an exact reviewed release plan first."); return
        }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        let args = ["--expected", commit, "--plan", release.plan.path, "--plan-sha256", digest]
        process(stageScript, ["recovery-permissions-preview"] + args) { status, report in
            guard status == 0, let bytes = report.data(using: .utf8),
                  let value = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  value["kind"] as? String == "recovery_vault_permissions",
                  let fingerprint = value["fingerprint"] as? String,
                  fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil,
                  value["target_mode"] as? String == "0700" else {
                self.append("HOLD: no verified permission review."); return
            }
            if value["current_mode"] as? String == "0700" {
                self.append("Recovery vault is already private. Review the history status above; unresolved runs block migration.")
                return
            }
            guard self.review("Tighten only the reviewed recovery directory?", report) else { return }
            self.process(self.stageScript, ["recovery-permissions-repair"] + args +
                         ["--fingerprint", fingerprint])
        }
    }

    @objc private func rollback() {
        guard let directory = chooseFile(directory: true) else { return }
        process(controller, ["rollback-preview", "--run", directory.path]) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  value["kind"] as? String == "prebootstrap_recovery_review",
                  value["run"] as? String == directory.path,
                  let digest = value["fingerprint"] as? String,
                  digest.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else {
                self.append("HOLD: no verified pre-bootstrap recovery; preserve evidence.")
                return
            }
            if self.review("Approve exact pre-bootstrap rollback?", report) {
                self.process(self.controller, ["rollback", "--run", directory.path,
                                               "--fingerprint", digest])
            }
        }
    }

    @objc private func retirementReview() {
        process(retirement, ["native-list"]) { status, report in
            guard status == 0, let data = report.data(using: .utf8),
                  let parsed = ReleaseIdentity.json(data),
                  let rows = parsed["candidates"] as? [[String: Any]],
                  let quiet = parsed["quiescent"] as? Bool else {
                self.append("HOLD: exact retirement inventory unavailable.")
                return
            }
            guard quiet else {
                self.append("Retirement requires an independently reviewed stopped hold and an empty pending queue. Age candidates are inspection only.")
                return
            }
            guard !rows.isEmpty else {
                self.append("No eligible age candidates with retained integration receipts.")
                return
            }
            let selection = NSAlert()
            selection.messageText = "Select one age candidate for preservation review"
            selection.informativeText = "Selection is not consent to delete. Preservation checks run before the separate click-only review."
            selection.addButton(withTitle: "Inspect")
            selection.addButton(withTitle: "Cancel")
            let menu = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 640, height: 26), pullsDown: false)
            var valid: [(String, String)] = []
            for row in rows {
                guard let job = row["job_id"] as? String,
                      let digest = row["job_sha256"] as? String,
                      let repo = row["repo"] as? String,
                      job.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", options: .regularExpression) != nil,
                      ReleaseIdentity.hex(digest, 64) else { continue }
                valid.append((job, digest))
                menu.addItem(withTitle: job + " — " + (repo as NSString).lastPathComponent)
            }
            guard !valid.isEmpty else { return }
            selection.accessoryView = menu
            guard selection.runModal() == .alertFirstButtonReturn,
                  valid.indices.contains(menu.indexOfSelectedItem) else { return }
            let (job, digest) = valid[menu.indexOfSelectedItem]
            self.process(self.retirement, ["native-preview", job, digest]) { code, rendered in
                guard code == 0, let bytes = rendered.data(using: .utf8),
                      let review = ReleaseIdentity.json(bytes),
                      review["kind"] as? String == "native_retirement_review",
                      review["job_id"] as? String == job,
                      review["job_sha256"] as? String == digest,
                      review["release_commit"] as? String == self.release.commit,
                      review["service_changes"] as? Bool == false,
                      let fingerprint = review["fingerprint"] as? String,
                      ReleaseIdentity.hex(fingerprint, 64) else {
                    self.append("HOLD: full preservation review did not pass.")
                    return
                }
                guard self.review("Retire this exact inspected checkout?", rendered) else { return }
                self.process(self.retirement, ["native-execute", job, digest, fingerprint])
            }
        }
    }

    @objc private func candidates() {
        guard let directory = chooseFile(directory: true) else { return }
        let url = directory.resolvingSymlinksInPath().standardizedFileURL.path
        let approved = URL(fileURLWithPath: root).resolvingSymlinksInPath().standardizedFileURL.path
        guard url != approved && url.hasPrefix(approved + "/") else {
            append("HOLD: repository is outside configured allowed root.")
            return
        }
        process(workspace, ["--state-dir", state, "lifecycle", "--repo", url,
                             "--candidates", "--candidate-limit", "100"])
        append("This is read-only age triage. The operator-only GC gate is unchanged.")
    }
}

private final class ClickOnlyApprovalButton: NSButton {
    fileprivate var trackingClick = false
    override var acceptsFirstResponder: Bool { false }
    override func performKeyEquivalent(with event: NSEvent) -> Bool { false }
    override func mouseDown(with event: NSEvent) {
        guard event.type == .leftMouseDown else { return }
        trackingClick = true
        defer { trackingClick = false }
        super.mouseDown(with: event)
    }
}
private final class ReviewDecision: NSObject {
    var approved = false
    @objc func approve(_ sender: ClickOnlyApprovalButton) {
        guard sender.trackingClick else { return }
        approved = true
        NSApp.stopModal()
    }
    @objc func cancel(_ sender: NSButton) { NSApp.stopModal() }
}
private final class BoundedCapture {
    private let lock = NSLock()
    private let eof = DispatchSemaphore(value: 0)
    private var bytes = Data()
    private var overflow = false
    func consume(_ handle: FileHandle) {
        let next = handle.availableData
        lock.lock()
        defer { lock.unlock() }
        if next.isEmpty {
            eof.signal()
            return
        }
        let remaining = max(0, 2_000_000 - bytes.count)
        bytes.append(next.prefix(remaining))
        if next.count > remaining { overflow = true }
    }
    func finish() -> (String, Bool) {
        let complete = eof.wait(timeout: .now() + 3) == .success
        lock.lock()
        defer { lock.unlock() }
        return (String(decoding: bytes, as: UTF8.self), complete && !overflow)
    }
}
// Shared with the disposable native diagnostics regression. The production
// caller accepts only verified release scripts and an exact pinned interpreter.
private func runControllerProcess(executable: URL, arguments: [String],
                                  directory: URL, home: String) -> (Int32, String) {
    let task = Process()
    task.executableURL = executable
    task.arguments = arguments
    task.currentDirectoryURL = directory
    task.standardInput = FileHandle.nullDevice
    let pipe = Pipe()
    task.standardOutput = pipe
    task.standardError = pipe
    let capture = BoundedCapture()
    pipe.fileHandleForReading.readabilityHandler = { handle in capture.consume(handle) }
    // Do not inherit credential-bearing environment from a caller.
    task.environment = [
        "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": home,
        "PYTHONDONTWRITEBYTECODE": "1"
    ]
    var status: Int32 = 3
    var message = ""
    do {
        try task.run()
        pipe.fileHandleForWriting.closeFile()
        task.waitUntilExit()
        let result = capture.finish()
        status = result.1 ? task.terminationStatus : 3
        message = result.1 ? result.0 : "HOLD: incomplete or oversized output; reconcile before retry.\n" + String(result.0.suffix(8192))
    } catch {
        message = "HOLD: failed to start operator controller: " + error.localizedDescription
    }
    pipe.fileHandleForReading.readabilityHandler = nil
    return (status, message)
}

// Read-only check of precisely the GUI startup identity, plus the private plan.
if CommandLine.arguments.count == 2 && CommandLine.arguments[1] == "--verify-staged" {
    var diagnostics: [String] = []
    guard let verified = ReleaseIdentity.currentBundle(report: { diagnostics.append($0) }),
          verified.planBytes() != nil else {
        diagnostics.append("Staged release or exact private plan failed verification")
        fputs("HOLD: " + diagnostics.joined(separator: "\n") + "\n", stderr)
        exit(3)
    }
    print("NATIVE_STAGED_VERIFIED " + verified.commit)
    exit(0)
}
let app = NSApplication.shared
let delegate = MaintenanceController()
app.delegate = delegate
app.run()
