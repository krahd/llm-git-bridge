# Workspace path resolution under the home-read restriction

## Incident and cause

On 21 December 2026, a governed artwork-rendering job failed before its first
Node test or Blender process ran. The coordinator completed, but its child
returned exit code 1: Node's entrypoint loader could not `lstat` a home-directory
ancestor. The installed release was `5a5730106945fd30d8f4aeb3f52339a0d10e934c`.
The same nested-workspace symptom had been recorded on 2 December in
[issue 90](https://github.com/krahd/llm-git-bridge/issues/90#issuecomment-7362887459).

`workspace._workspace_sandbox_profile` denied every `file-read*` operation
beneath the operator home, then allowed reads beneath the worktree and its Git
metadata roots. Node resolves an entrypoint by inspecting each path ancestor.
Those ancestors were outside the permitted subtrees even though the target
script was inside an authorised worktree. The direct raw-repository profile
and other fixed helper profiles had metadata exceptions; the workspace profile
did not.

The former workspace tests used temporary repositories outside the denied home
and did not execute a Node entrypoint there. Those tests could pass without
exercising the failing path.

## Bounded correction

The workspace profile permits `file-read-metadata` on the exact literal
ancestors of its resolved worktree and Git roots that fall within the denied
home. It omits ancestors already covered by an existing permitted root and
adds no exception for roots outside the denied home.

The correction does not grant ancestor directory listings or file contents,
recursive home reads, additional write roots or network access. It changes no
request classification, approval setting, coordinator Git authority, journal,
lock, release path or service-management capability. No environment variable
disables the sandbox for the new tests or for job execution.

## Incident-to-test map

| Boundary | Regression |
| --- | --- |
| Missing ancestor permission | Portable exact-clause regression fails against the former profile and passes with the correction. |
| Minimal metadata scope and escaped paths | Exact set includes only necessary literal ancestors within the denied home; a path containing spaces and quotes is covered. Roots outside home add no exception. |
| Real Node entrypoint loading | Direct macOS tests execute both CommonJS and ES-module entrypoints through the production `_run_job_shell` and Seatbelt profile. |
| Ordinary and linked repositories | Both a standalone checkout and a linked worktree with separate common Git metadata are exercised. |
| Existing write capability | A worktree output and per-request scratch output remain writable. |
| Private data and directory contents | Synthetic private-file reads, private-directory metadata, ancestor listings and a symlink escaping to private data remain denied. |
| Write and network confinement | A write to a synthetic outside ancestor and a TCP connection to an inert loopback listener remain denied. |

The native fixtures use a new private test directory as the denied home. This
is an explicit home-path substitution so the Node executable may reside in a
hosted runner's tool cache. The actual production profile generator, Git-root
discovery, child runner and macOS Seatbelt enforcement remain under test; no
mock or Node permission flag substitutes for the sandbox. Only synthetic
private files are probed. The tests do not inspect the operator's personal
files or require production service changes.

## Preparation evidence, 21 December 2026

The complete source was verified against all 291 canonical Git blob identities
at the incident release. On the available Linux/Python 3.12 preparation host,
the three portable workspace security tests pass and the two native tests skip
explicitly. The new ancestor test fails against the unmodified release;
independent review reproduced that difference and found no blocking source
defect. Both JavaScript fixtures also pass Node syntax checking.

Both mandatory full suites were run without suppressing failures. The core
suite ran 392 tests with one failure and two errors: the host denies creation
of Unix sockets used by the three harness-protocol tests. The bridge suite ran
835 tests with three failures, two errors and twelve platform skips. Its five
failures concern the two legacy execution/replay cases, two qualification
scratch-path cases and the Mac-only launcher's origin-check fixture. All eight
failing cases were rerun against an unchanged source snapshot and reproduced
the same failures. These are baseline/environment limitations, not passing
qualification. No failing test was removed or weakened.

The local preparation establishes the bounded source correction and portable
regression sensitivity. It does not establish the native assertions, release
qualification, deployment or a completed artwork render.

## Release and acceptance boundary

Run both repository suites required by `AGENTS.md`. The direct macOS suite
must run without `_LOCAL_EXECUTOR_NESTED_VALIDATION`; its workspace Node tests
must execute, not skip for a missing runtime. The canonical workflow already
runs that direct suite in the macOS regression lane and installed
qualification rehearsal. Linux results alone cannot establish Seatbelt
behaviour.

Before recommending an installed update, require all exact-revision PR jobs,
the exact-main push jobs, both Python 3.11 and 3.13 deployment rehearsals, and
the bootstrap artifact, following [release assurance](RELEASE_ASSURANCE.md).
The independent native update controller must qualify the staged release on
the operator Mac before any cutover. Production acceptance additionally
requires the verified single owner and mailbox canary, followed by a bounded
execution in the existing preserved job. A passing source test is not proof
that the installed coordinator changed or that rendering completed.

An advisory update proposal carries no permission to stage, repair production
permissions or restart the bridge. The native menu or its previously selected
standing update policy owns those operations. Preserve the existing failed
request receipt and job; do not replay it, remove its evidence, or create a
second daemon to apply this correction.
