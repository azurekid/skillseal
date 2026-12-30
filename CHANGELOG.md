# Changelog

## Unreleased

**After upgrading, MCP servers are not checked until you turn it on.** Run `skillseal` and choose
**Check MCP servers too**, or run `skillseal mcp on`. Turning on blocking from the start screen or VS Code
also turns it on.

- Approving now asks for a real decision, in VS Code and in the terminal. You open the important files first,
  and answer every warning separately, with the line and what can go wrong. The preselected answer never
  approves. "Approve all without warnings" is gone.
- Decline a skill: it is taken away from your agents, and Skillseal remembers that you did not want that version.
- An organization can keep approvals to itself with `skillseal setup organization --no-personal-approvals`.
  Running team setup again applies a changed choice and otherwise keeps your personal key.
- Approve MCP servers as well as skills, for Claude Code, Copilot, Codex, Gemini CLI and OpenCode. You see
  the exact command or address, with passwords hidden, and warnings such as "can download a newer version
  by itself". Any change needs a new approval. What a server does is not checked; see
  [what is covered](REFERENCE.md#mcp-servers).
- `skillseal mcp list|approve|withdraw|on|off`. `check`, `run` and `status` include MCP servers.
- Policy fields `check_mcp_servers` and `approved_mcp_servers`. A project cannot set them.
- [VS Code extension](vscode/README.md) with the program included. One click protects your agents.
  Read skills with suspicious lines underlined, then approve or decline them without a terminal.
- Uninstalling the extension removes the hooks, program, settings, log and personal approval key
  that it created. A setup made in a terminal is left alone.
- Standalone versions for Intel Macs and ARM64 Linux.
- `skillseal editor`, the interface that editor extensions use. It applies the same rules as the
  start screen.

## 0.5.0

**After upgrading, run `skillseal install AGENT --scope user` (or setup) again and then
`skillseal doctor`.** Hook commands changed; Codex asks you to approve them again.

### Easier to use

- New start screen. `skillseal` shows whether each agent is protected and which skills need
  approval, and preselects the next step. Arrow keys work on macOS, Linux and Windows;
  `skillseal menu --plain` keeps numbered lists.
- Set up in one confirmation: it finds your agents, creates a personal approval key, connects
  all agents at once and tests them. If one file cannot be written, nothing changes.
- Review skills on screen: findings in plain language, files with hidden characters visible,
  then approve, skip or remove. Removed skills move to `~/.skillseal/removed`.
- Turn blocking on or off and remove protection without editing files.
- The installers open Skillseal when they finish. Set `SKILLSEAL_NO_SETUP=1` to prevent this;
  scripts and CI are not affected.
- `skillseal status [--json]` for scripts and editor extensions.
- A [user guide](USER-GUIDE.md) with screenshots.

### Guard bypasses closed

- Refuse a user policy that the environment places inside the current project. Claude
  Code and Gemini CLI pass project-defined variables to hooks, so a repository could
  supply its own policy and signer. A cache inside the project is ignored.
- Keep checking the skills of the folder in which a session started after `cd`.
- Check Claude Code skills in subfolders before the call that loads them, and the main
  checkout's skills in worktrees. `check`, `run` and `setup` search subfolders.
- Check Copilot plugins, `COPILOT_SKILLS_DIRS`, `skillDirectories`, `COPILOT_HOME` and
  `CLAUDE_CONFIG_DIR`. **Unsigned skills there now block in enforce mode.**
- Visit each folder once during discovery. Symlink loops could stall the hook until
  Copilot's timeout, which allows the call. The hook now also decides after 45 seconds.
- Fail verification when a folder inside a skill cannot be read; its files were ignored.
- Clear `PYTHONPATH` and `PYTHONHOME` in hook commands on macOS and Linux, and remove the
  undocumented `SKILLSEAL_BIN` override from the OpenCode and OpenClaw plugins.
- `skillseal run` refuses projects that disable the agent's hooks or redirect Skillseal.
- Escape control and invisible characters in names, so a file name cannot forge output
  in terminals, CI logs or the agent's context.
- Sign only what was scanned: a skill that changes during or after the scan is refused.
- Report malformed signatures as invalid instead of stopping the whole check.

### Added

- `skillseal doctor` runs the installed hooks against an unsigned skill. Hooks from project
  files run only if they are identical to what Skillseal writes.
- Scan rules for invisible text, concealment, remote instructions, guard tampering,
  obfuscated code, reverse shells, persistence, secret files, executables and risky
  frontmatter. See the [rule table](ADMINISTRATION.md#tune-scan-results-and-add-threat-intelligence).
- Scan wrapped sentences, continued commands, look-alike letters and UTF-16 text.
  UTF-16 files were previously skipped as binary.
- `skillseal scan --sarif FILE`.

### Fixed

- Repair AgentLens scanning on `main`: a merge left `_collect` broken, so every upload
  failed and approval runs that use it removed existing signatures.
- Bind suppressions of whole-file findings to the file's SHA-256. A replaced binary could
  keep its suppression. Existing suppressions of `SS401` and file-level findings must be renewed.
- Limit the audit log to about 10 MB and make new logs readable by the owner only.
- Find the repository policy from subfolders. Fix broken links in the documentation.

### Also in this release

- Present Skillseal as part of the AgentLens family, with cross-links between
  the projects. The package, `skillseal` command, action, configuration paths
  and file formats are unchanged.
- Declare `certifi` as a dependency. `model-signing` imports it without
  declaring it, and current `sigstore` releases no longer install it, so fresh
  installations failed every verification.
- Rate scan findings by destination instead of keywords. Credential wording
  without a destination is `LOW`, negated or quoted injection phrases are
  `MEDIUM`, and download-and-execute commands depend on their source. Detect
  `irm … | iex` and other PowerShell download-and-execute forms. Report binary
  files that cannot be content-scanned. Every finding has a rule ID and fingerprint.
- Add `skillseal scan --config` for reviewer-maintained trusted domains,
  severity overrides (including AgentLens rules) and line-bound suppressions,
  and `--json` output.
- Add opt-in threat intelligence: offline indicator feeds (`--ioc-feed`) and
  abuse.ch URLhaus, ThreatFox and MalwareBazaar lookups (`--threat-intel abusech`)
  that send only hostnames, URLs and file hashes. Known-malicious indicators are
  `CRITICAL`. Add the `threat-intel-auth-key` action input and the
  `abusech-auth-key` reusable-workflow secret.
- Upload all skills of an AgentLens scan or approval run together instead of
  one request per skill, keeping per-skill results, so repositories with more
  than ten skills no longer hit the service rate limit and lose approvals.
  Retry brief rate-limit responses and accept file-level (line 0) findings.
- Scan files AgentLens cannot or does not inspect with the local heuristics,
  noted as `SS402`, instead of failing the scan. Previously most real skills
  (with `LICENSE.txt`, schemas or fonts) failed with a scan error and lost
  approval. Binary files and overlong lines are no longer uploaded; `SKILL.md`
  must still be inspected by AgentLens.
- Scan the same files that signing covers: symlinks and Git metadata are scan
  errors instead of being skipped.
- Discover skills in folders named `node_modules`, `.venv`, `venv` or
  `__pycache__`; previously they were never verified.
- Reject non-boolean `allow_repo_signers` and non-list `trusted_signers` or
  `skill_roots` in policies. A quoted `"false"` previously trusted repository
  signers. Affected policies now fail closed with a policy error.

## 0.4.7

- Reject `.git` directories and pointer files inside skills during signing and
  verification, including nested and case-variant entries. Previously ignored
  Git metadata could change without invalidating approval. Rejection happens
  before cache lookup; parent repository metadata remains unaffected.
- Skip Git metadata during AgentLens scans.

## 0.4.6

- Add a guided terminal menu (`skillseal` or `skillseal menu`) for checks,
  protection setup, enforcement, demonstration, and local scanning/signing.
- Add explicitly confirmed personal-key creation outside the project, preserving
  existing trust policies and respecting managed/CA-issued-only restrictions.

## 0.4.5

- Add optional `require_ca_issued` policy and `init --require-ca-issued`:
  reject raw-key signatures, self-issued signing certificates and CA signing
  certificates while retaining configured CA roots and Sigstore verification.

## 0.4.4

- Add `skillseal run` to verify discovered skills before starting an agent
  command, refusing launch on verification failures regardless of policy mode.
- Recommend isolated Python installation with pipx or uv. Build and test wheel
  and source release packages, attest them and the checksum manifest, and keep
  standalone binaries available as an optional installation path.
- Show successful scanner output, including scans of unchanged skills.
- Remove existing approval signatures when scans reject a skill or cannot
  complete, or a selected signed folder loses its `SKILL.md`. Commit signature
  removals even when the approval step fails.
- Add opt-in AgentLens file scanning with strict completeness checks and
  CRITICAL severity support. Keep local heuristic scanning as the default
  and document the remote service's disclosure and retention behavior.

## 0.4.3

- Show each effective trusted signer's name, type and key/certificate paths or
  Sigstore identity constraints in readable `skillseal check` output.
  JSON output remains unchanged.
- Let confirmed bundle setup replace the exact empty default user policy with
  the package's approval key and audit-first settings, retaining a backup.
  Custom policies, revocations and existing approval keys remain protected.
- Document the installed trust policy and correct the exported package paths
  in the signing and quick-start instructions.

## 0.4.2

- Explain `enforce`, `warn` and `audit` modes in CLI output and `init --help`.
- Clarify mode behavior, configuration and defaults in the README and reference.
- Save generated team packages outside the signing checkout and support multiple
  GitHub workflow signers in one user policy.

## 0.4.1

- Give individual developers and private repositories a first-class setup path,
  alongside optional team sharing, without implying corporate accounts or
  administrators are required.
- Replace the long onboarding pages with short install, developer and team
  setup steps. Move custom signing and incident-response details to the
  advanced administration guide, keeping the normal path free of policy JSON
  and cryptography explanations.
- Allow organization setup to reuse an original private key using `--private-key`,
  retaining an existing workflow and GitHub approval secret instead of forcing
  users to create another authority. Show fingerprint and secret-match limits
  before confirmation; never overwrite existing team outputs or rotate trust.
- Explain recovery from an existing approval secret and how to verify that the
  GitHub signer matches the generated team policy.

## 0.4.0

- Add `skillseal demo`, with embedded signed examples in wheels and standalone builds.
- Add guided `setup organization` repository scaffolding, protected private-key
  backup, explicit GitHub secret upload, a commit-pinned signing action, and a
  public-only team onboarding ZIP.
- Add `setup --bundle` with explicit authority confirmation, strict bounded ZIP
  validation, audit-first user hooks, backups, rollback, and protection for
  existing authorities and managed policies. Add readiness-gated `setup enforce`.
- Make role-based administrator/developer building blocks the primary onboarding
  path; retain manual instructions for advanced trust arrangements.
- Add two pre-signed starter skills, an explicit demo-only trust policy, a public
  key fingerprint, and a checksummed/attested starter ZIP in release assets.
- Clarify user policy folders, required filenames, and copying both the policy
  and public key for nontechnical users.
- Replace decorative CLI check output with a compact plain-text report, explicit
  approval statuses, consistent verification details, and clear next steps.
  JSON output, hook responses, and exit codes remain unchanged.

## 0.3.1

- Support organization approval keys and dedicated certificate anchors in the
  action and reusable workflow, with explicitly passed GitHub secrets.
- Make organization approval the recommended setup and the reusable workflow's
  default. Keep the composite action's keyless default for compatibility.
- Scan before writing private credentials, exclude PEM inputs from scanner
  subprocesses, verify produced signatures, and clean temporary credential files.
- Add a reusable approval workflow and a small caller example for skills repos.
- Bind shared-workflow trust to the caller's signed Fulcio Build Config URI;
  require upgraded verifiers and do not trust a shared identity on its own.
- Verify newly produced signatures and use the actual shared signing identity
  for unchanged-skill checks.
- Add real reusable-signing CI coverage and local caller-binding tests.

## 0.3.0

- Add portable `skillseal digest` content identifiers and authoritative-policy
  `revoked_skills` denials. Copying or re-signing identical content does not
  bypass a content denial.
- Check content revocations before accepting cached approvals.
- Invalidate cached approvals when configured public-key or certificate files
  change, not just when their configured paths change.
- Add an offline internal / external publisher trust lab, exercised by the
  existing Windows, macOS, and Linux CI matrix.
- Document emergency signer removal, content withdrawal, policy rollout,
  recovery, certificate-store limits, and host enforcement limits.
- Include the built-in heuristic scanner introduced since 0.2.1.

### Release validation

Before tagging `v0.3.0`, require the test matrix, offline trust lab, real Sigstore
CI job, and manual standalone release-workflow build to pass. Publish through
the existing tag-triggered release workflow; it produces platform archives,
SHA256 checksums, and GitHub build provenance. Do not publish a release or claim
Windows/Linux verification based only on a local macOS run.
