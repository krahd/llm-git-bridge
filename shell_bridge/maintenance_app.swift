import AppKit
import CryptoKit
import Foundation

/// Independent operator UI. It never reads the bridge mailbox and never
/// installs a second LaunchAgent. The guarded v6 controller retains authority.
final class MaintenanceController: NSObject, NSApplicationDelegate {
    private let info = Bundle.main.infoDictionary ?? [:]
    private var window: NSWindow!
    private var output: NSTextView!
    private var busy = false
    private var currentPlan: URL?

    private var python: String { info["MaintenancePythonPath"] as? String ?? "" }
    private var controller: String { info["MaintenanceControllerPath"] as? String ?? "" }
    private var stageScript: String { info["MaintenanceStagePath"] as? String ?? "" }
    private var workflow: String { info["MaintenanceWorkflowPath"] as? String ?? "" }
    private var workspace: String { info["MaintenanceWorkspacePath"] as? String ?? "" }
    private var state: String { info["MaintenanceStateDir"] as? String ?? "" }
    private var root: String { info["MaintenanceAllowedRoot"] as? String ?? "" }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        window = NSWindow(contentRect: NSRect(x: 200, y: 180, width: 850, height: 610),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Local Executor Bridge — operator maintenance"
        window.minSize = NSSize(width: 710, height: 480)
        let content = NSView(frame: window.contentView!.bounds)
        content.autoresizingMask = [.width, .height]
        window.contentView = content

        let explanation = NSTextField(labelWithString:
            "Runs locally after your explicit review. No mailbox requests, daemon self-upgrade or automatic deletion.")
        explanation.frame = NSRect(x: 22, y: 548, width: 800, height: 25)
        explanation.autoresizingMask = [.width, .minYMargin]
        content.addSubview(explanation)

        let actions: [(String, Selector)] = [
            ("Read-only census", #selector(census)),
            ("Sync canonical source", #selector(syncSource)),
            ("Stage checked-out release", #selector(stageRelease)),
            ("Qualify release on Mac", #selector(qualifyRelease)),
            ("Review upgrade plan", #selector(choosePlan)),
            ("Migrate reviewed release", #selector(migrate)),
            ("Verify installed owner", #selector(verify)),
            ("Review rollback", #selector(rollback)),
            ("Review worktree candidates", #selector(candidates))
        ]
        for (i, item) in actions.enumerated() {
            let button = NSButton(title: item.0, target: self, action: item.1)
            button.bezelStyle = .rounded
            let col = i % 3, row = i / 3
            button.frame = NSRect(x: 22 + col * 270, y: 503 - row * 45,
                                  width: 255, height: 32)
            button.autoresizingMask = [.minYMargin]
            content.addSubview(button)
        }

        let scroll = NSScrollView(frame: NSRect(x: 22, y: 22, width: 805, height: 377))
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
    }

    private func append(_ text: String) {
        DispatchQueue.main.async {
            self.output.string += text + "\n"
            self.output.scrollToEndOfDocument(nil)
        }
    }

    private func process(_ script: String, _ arguments: [String],
                         completion: ((Int32, String) -> Void)? = nil) {
        guard !busy else { append("Another operator action is still running."); return }
        guard python.hasPrefix("/") && script.hasPrefix("/") else {
            append("HOLD: installed operator paths are invalid.")
            return
        }
        busy = true
        let invocation = [script] + arguments
        append("Executing reviewed local operation: " + arguments.first! + "\n")
        DispatchQueue.global(qos: .userInitiated).async {
            let task = Process()
            task.executableURL = URL(fileURLWithPath: self.python)
            task.arguments = invocation
            task.standardInput = FileHandle.nullDevice
            let pipe = Pipe()
            task.standardOutput = pipe
            task.standardError = pipe
            // Do not inherit credential-bearing environment from a caller.
            task.environment = [
                "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": NSHomeDirectory(),
                "PYTHONDONTWRITEBYTECODE": "1"
            ]
            var status: Int32 = 3
            var message = ""
            do {
                try task.run()
                let raw = pipe.fileHandleForReading.readDataToEndOfFile()
                task.waitUntilExit()
                status = task.terminationStatus
                if raw.count > 2_000_000 {
                    message = "HOLD: output exceeded review limit."
                    status = 3
                } else {
                    message = String(decoding: raw, as: UTF8.self)
                }
            } catch {
                message = "HOLD: failed to start operator controller: " + error.localizedDescription
            }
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

    @objc private func syncSource() {
        process(stageScript, ["sync-preview"]) { status, text in
            guard status == 0,
                  let bytes = text.data(using: .utf8),
                  let preview = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  let old = preview["local_commit"] as? String, old.count == 40,
                  let target = preview["canonical_commit"] as? String, target.count == 40 else {
                self.append("HOLD: canonical GitHub source preview failed.")
                return
            }
            guard old != target else {
                self.append("Source checkout already matches canonical GitHub main.")
                return
            }
            if self.review("Fast-forward this exact source revision?",
                           "Local: " + old + "\nCanonical GitHub main: " + target +
                           "\nNo reset, force or clean. Untracked rollback files remain.") {
                self.process(self.stageScript,
                             ["sync", "--expected-local", old, "--expected", target])
            }
        }
    }

    @objc private func stageRelease() {
        process(stageScript, ["preview"]) { code, response in
            guard code == 0,
                  let data = response.data(using: .utf8),
                  let preview = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let commit = preview["source_commit"] as? String,
                  commit.count == 40,
                  let releaseDir = preview["release_dir"] as? String else {
                self.append("HOLD: no verified source-stage preview.")
                return
            }
            let description =
                "GitHub source revision: " + commit +
                "\\nRelease: " + releaseDir +
                "\\nCreate an inert release, with fixed conversation workflows." +
                "\\nThe live daemon will NOT be changed or restarted."
            if self.review("Stage exact reviewed release?", description) {
                self.process(self.stageScript, ["stage", "--expected", commit]) { status, result in
                    guard status == 0,
                          let bytes = result.data(using: .utf8),
                          let staged = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                          staged["status"] as? String == "staged_verified",
                          staged["commit"] as? String == commit,
                          let path = staged["plan_path"] as? String else {
                        self.append("HOLD: no verified staging result; inspect state before retry.")
                        return
                    }
                    self.currentPlan = URL(fileURLWithPath: path)
                    self.append("Source staged. Operator-owned plan selected. Review full plan before migration.")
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
        let alert = NSAlert()
        alert.messageText = heading
        alert.informativeText = text
        alert.alertStyle = .warning
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Approve once")
        // No default destructive action. The review is this exact local UI.
        return alert.runModal() == .alertSecondButtonReturn
    }

    @objc private func choosePlan() {
        guard let url = chooseFile(directory: false) else { return }
        guard url.pathExtension == "json", let data = try? Data(contentsOf: url),
              data.count < 64_000,
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              value["keeper_label"] as? String == "net.laurenzo.local-executor-bridge",
              let release = value["release_commit"] as? String, release.count == 40 else {
            append("HOLD: invalid or oversized upgrade plan.")
            return
        }
        let rendered = String(data: data, encoding: .utf8) ?? ""
        append("PLAN REVIEW: " + url.path + "\n" + rendered)
        if review("Select this exact operator plan?", rendered) {
            // Capture the exact reviewed bytes outside any agent-writable Git
            // root. Re-reading a mutable source plan at migration time would
            // otherwise create a plan-substitution race after human review.
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            let vault = URL(fileURLWithPath: NSHomeDirectory())
                .appendingPathComponent("Library/Application Support/llm-git-bridge/operator-plans",
                                        isDirectory: true)
            do {
                try FileManager.default.createDirectory(at: vault,
                    withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                guard vault.resolvingSymlinksInPath() == vault.standardizedFileURL else {
                    append("HOLD: operator plan vault contains a symlink.")
                    return
                }
                let pinned = vault.appendingPathComponent(digest + ".json")
                if FileManager.default.fileExists(atPath: pinned.path) {
                    guard try Data(contentsOf: pinned) == data else {
                        append("HOLD: prior operator plan snapshot has changed.")
                        return
                    }
                } else {
                    try data.write(to: pinned, options: .atomic)
                    try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                                           ofItemAtPath: pinned.path)
                }
                currentPlan = pinned
                append("Reviewed plan copied into private operator vault: " + digest)
            } catch {
                append("HOLD: unable to preserve exact reviewed plan: " + error.localizedDescription)
            }
        }
    }

    private func runWithFreshCensus(_ trustedController: String,
                                    _ buildArgs: @escaping (String) -> [String]) {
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
            let next = buildArgs(fingerprint)
            guard let data = try? Data(contentsOf: selectedPlan),
                  data.count < 64_000,
                  let exactPlan = String(data: data, encoding: .utf8) else {
                self.append("HOLD: reviewed plan is no longer readable.")
                return
            }
            self.append("Selected operator plan: " + plan)
            if self.review("Execute high-impact operator action?",
                           "Exact operator plan:\n" + exactPlan +
                           "\nCensus fingerprint: " + fingerprint +
                           "\nThe existing controller will independently recheck all state.") {
                self.process(trustedController, next)
            }
        }
    }

    private func selectedReleaseCommit() -> String? {
        guard let plan = currentPlan, let data = try? Data(contentsOf: plan),
              data.count < 64_000,
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              value["keeper_label"] as? String == "net.laurenzo.local-executor-bridge",
              let commit = value["release_commit"] as? String,
              commit.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil else {
            return nil
        }
        return commit
    }

    private func verifiedReleaseArtifact(_ relative: String, _ digestKey: String) -> String? {
        guard let selected = currentPlan, let planData = try? Data(contentsOf: selected),
              planData.count < 64_000,
              let plan = try? JSONSerialization.jsonObject(with: planData) as? [String: Any],
              let commit = plan["release_commit"] as? String,
              commit.range(of: "^[0-9a-f]{40}$", options: .regularExpression) != nil,
              let directory = plan["release_dir"] as? String else { return nil }
        let expectedDirectory = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent(".local/share/local-executor-bridge-releases/" + commit,
                                    isDirectory: true)
        let base = URL(fileURLWithPath: directory, isDirectory: true)
        guard base.standardizedFileURL == expectedDirectory.standardizedFileURL,
              base.resolvingSymlinksInPath() == base.standardizedFileURL else {
            return nil
        }
        let manifestURL = base.appendingPathComponent("install-manifest.json")
        guard manifestURL.resolvingSymlinksInPath() == manifestURL.standardizedFileURL,
              let manifestData = try? Data(contentsOf: manifestURL), manifestData.count < 64_000,
              let manifest = try? JSONSerialization.jsonObject(with: manifestData) as? [String: Any],
              manifest["source_commit"] as? String == commit,
              let digest = manifest[digestKey] as? String,
              digest.count == 64 else { return nil }
        let file = base.appendingPathComponent(relative)
        guard file.resolvingSymlinksInPath() == file.standardizedFileURL,
              let data = try? Data(contentsOf: file), data.count < 2_000_000 else {
            return nil
        }
        let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return actual == digest ? file.path : nil
    }

    private func qualificationURL(_ commit: String) -> URL {
        URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent("Library/Application Support/llm-git-bridge/operator-qualifications",
                                    isDirectory: true)
            .appendingPathComponent(commit + ".json")
    }

    private func verifyQualification(_ commit: String) -> Bool {
        let url = qualificationURL(commit)
        guard !FileManager.default.fileExists(atPath: url.path, isDirectory: nil)
                || url.resolvingSymlinksInPath() == url.standardizedFileURL else { return false }
        guard let data = try? Data(contentsOf: url), data.count < 16_384,
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              value["schema"] as? Int == 1,
              value["source_commit"] as? String == commit,
              value["macos_version"] as? String == ProcessInfo.processInfo.operatingSystemVersionString,
              value["static_passed"] as? Bool == true,
              value["core_passed"] as? Bool == true,
              value["mac_passed"] as? Bool == true else {
            return false
        }
        return true
    }

    private func saveQualification(_ commit: String) -> Bool {
        let url = qualificationURL(commit)
        let folder = url.deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(at: folder,
                withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            guard folder.resolvingSymlinksInPath() == folder.standardizedFileURL,
                  !FileManager.default.fileExists(atPath: url.path) else {
                append("HOLD: qualification vault is redirected or a record already exists.")
                return false
            }
            let record: [String: Any] = [
                "schema": 1, "source_commit": commit, "static_passed": true,
                "core_passed": true, "mac_passed": true,
                "macos_version": ProcessInfo.processInfo.operatingSystemVersionString,
                "verified_at": ISO8601DateFormatter().string(from: Date())
            ]
            let data = try JSONSerialization.data(withJSONObject: record, options: [.sortedKeys])
            try data.write(to: url, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                                   ofItemAtPath: url.path)
            return true
        } catch {
            append("HOLD: unable to preserve qualification: " + error.localizedDescription)
            return false
        }
    }

    @objc private func qualifyRelease() {
        guard let commit = selectedReleaseCommit() else {
            append("HOLD: first select an exact reviewed operator release plan.")
            return
        }
        if verifyQualification(commit) {
            append("Exact source already qualified on this macOS installation: " + commit)
            return
        }
        guard let trustedWorkflow = verifiedReleaseArtifact(
                "conversation_workflows.py", "conversation_workflows_sha256") else {
            append("HOLD: staged release helper is missing, redirected or differs from its manifest.")
            return
        }
        let actions = ["bridge-static", "bridge-core-tests", "bridge-mac-tests"]
        let description = "Run fixed source checks and both Python suites on this Mac.\\n" +
                          "Expected canonical commit: " + commit +
                          "\\nTests run from an isolated Git snapshot and report failures."
        guard review("Qualify this exact source on Mac?", description) else { return }
        func next(_ index: Int) {
            if index >= actions.count {
                if self.saveQualification(commit) {
                    self.append("Mac qualification recorded for exact source: " + commit)
                }
                return
            }
            let action = actions[index]
            self.process(trustedWorkflow, [action, self.root]) { status, report in
                guard status == 0, let data = report.data(using: .utf8),
                      let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      value["source_commit"] as? String == commit,
                      value["action"] as? String == action,
                      (action == "bridge-static"
                        ? value["installer_syntax"] as? String == "passed"
                        : value["passed"] as? Bool == true) else {
                    self.append("HOLD: Mac qualification failed at " + action +
                                ". No release approval record created.")
                    return
                }
                next(index + 1)
            }
        }
        next(0)
    }

    @objc private func migrate() {
        guard let plan = currentPlan, let commit = selectedReleaseCommit() else {
            append("No valid operator release plan selected."); return
        }
        guard verifyQualification(commit) else {
            append("HOLD: run Qualify release on Mac for this exact source before migration.")
            return
        }
        guard let trustedController = verifiedReleaseArtifact(
                "v6_consolidate.py", "v6_consolidate_sha256") else {
            append("HOLD: staged migration controller differs from exact release manifest.")
            return
        }
        runWithFreshCensus(trustedController) { fingerprint in
            ["migrate", "--plan", plan.path, "--fingerprint", fingerprint]
        }
    }

    @objc private func verify() {
        guard let plan = currentPlan else { append("No reviewed plan selected."); return }
        guard let trustedController = verifiedReleaseArtifact(
                "v6_consolidate.py", "v6_consolidate_sha256") else {
            append("HOLD: no manifest-verified release controller.")
            return
        }
        process(trustedController, ["verify", "--plan", plan.path])
    }

    @objc private func rollback() {
        guard let directory = chooseFile(directory: true) else { return }
        append("Rollback candidate: " + directory.path)
        if review("Review operator rollback",
                  "Reverse only the controller's logged filesystem actions for:\n" +
                  directory.path + "\nServices remain disabled after rollback.") {
            process(controller, ["rollback", "--run", directory.path])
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

let app = NSApplication.shared
let delegate = MaintenanceController()
app.delegate = delegate
app.run()
