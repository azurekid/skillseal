# Get started with Skillseal

[Overview](README.md) | [Set up signing](APPROVAL.md) | [Technical reference](REFERENCE.md)

**Skills are instructions that your AI agent follows. Skillseal makes sure your agent
only uses the ones you approved, exactly as you approved them.**

You need one command and about five minutes. No account, no server, no Python.

## The short version

In VS Code, the [Skillseal extension](vscode/README.md) installs and sets up everything with one
click. Prefer pictures? The [user guide](USER-GUIDE.md) shows every step on screen.

1. **Install.** [Copy one command](#install-skillseal) into a terminal. When it is done,
   Skillseal opens by itself.
2. **Press Enter to set up.** Skillseal finds your agents, shows what it will change and
   asks before it changes anything. Nothing is blocked yet.
3. **Review your skills.** For each skill you see what it does and any warnings. Read it,
   then approve it, skip it or decline it. After that, do the same for your MCP servers.
4. **Turn on blocking.** Skillseal offers this when nothing is left to review.
5. **Close and reopen your agent.**

The recommended next step is always selected, so Enter is usually enough. Use the arrow
keys to choose something else and Esc to go back. To return later, open a terminal in your
project and type `skillseal`. The first screen shows whether you are protected:

![Status screen: Claude Code and GitHub Copilot are protected and all skills are approved.](docs/images/protected.png)

Did someone give you a `skillseal-team.zip` file? Choose **My team, and I received a setup
file** during setup. Skillseal looks for it in your project, Downloads and Desktop folders.

The rest of this guide has the details, the same steps as commands, and team setups.

<a id="step-1-install-skillseal"></a>
<a id="install-skillseal"></a>

## 1. Install Skillseal

The standalone installer is the simplest option. It does not require Python,
pip, pipx, or administrator access.

### Windows

Open PowerShell and run:

```powershell
irm https://raw.githubusercontent.com/azurekid/skillseal/main/install.ps1 | iex
```

The installer places `skillseal.exe` in your user `Programs` folder, updates your user
`PATH` and opens Skillseal. In terminals that were already open, `skillseal` works after
you reopen them.

### macOS or Linux

Open a terminal and run:

```bash
curl -fsSL https://raw.githubusercontent.com/azurekid/skillseal/main/install.sh | sh
```

Supported standalone targets:

| System | Supported |
| --- | --- |
| macOS, Apple silicon or Intel | Yes |
| Windows x64 | Yes |
| Linux x64 or ARM64, glibc 2.35 or newer | Yes |
| Other systems | Use the Python package option below |

The macOS/Linux installer adds `~/.local/bin` to the shell `PATH` and opens Skillseal.
To use the `skillseal` command afterward, open a new terminal, or add it to the current
terminal with:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### Install without opening Skillseal

The installers do not open Skillseal in scripts and CI. To prevent it elsewhere, set the
environment variable `SKILLSEAL_NO_SETUP=1`.

### Verify the standalone installation

```text
skillseal --version
```

The version must be `0.5.0` or newer. Older versions show a different menu.

If managed-device software controls block the standalone executable, use the
Python package installation or ask your administrator about the organization's
approved application policy.

### Alternative: Python package

Use this when the standalone binary is not available for your platform or is
blocked by application controls.

Python 3.10 or newer is required. [pipx](https://pipx.pypa.io/stable/installation/)
or [uv](https://docs.astral.sh/uv/getting-started/installation/) is recommended
because it keeps Skillseal dependencies isolated.

Download a wheel from the
[release page](https://github.com/azurekid/skillseal/releases), replace
`VERSION` with the release number, and run:

```text
pipx install "https://github.com/azurekid/skillseal/releases/download/vVERSION/skillseal-VERSION-py3-none-any.whl"
pipx ensurepath
```

With uv:

```text
uv tool install --from "https://github.com/azurekid/skillseal/releases/download/vVERSION/skillseal-VERSION-py3-none-any.whl" skillseal
uv tool update-shell
```

There is no package-index publication configured. Do not run
`pipx install skillseal` or `uv tool install skillseal`; it is not a supported
installation source.

For checksum and GitHub provenance verification, see
[verify a Python release](REFERENCE.md#verify-a-python-release). The standalone
installers verify their release checksum, but do not verify GitHub attestations.

<a id="five-minute-setup"></a>

## 2. Try it first

```text
skillseal demo
```

Expected: three `PASS` lines. The demo shows approved skills passing and edited
or unsigned skills being rejected. It does not change your settings or connect
to your agent.

## 3. Choose a trust setup

### Option A: Use approvals from someone you trust

Get a `skillseal-team.zip` package from the person or team that approves your
skills. Do not unzip it or accept it from an untrusted channel.

Open the project that contains your skills, then run:

```text
skillseal setup --bundle "/path/to/skillseal-team.zip"
```

For Claude Code, add `--agent claude`; for Codex use `--agent codex`, Gemini
CLI use `--agent gemini`, and OpenCode use `--agent opencode`.

Review the displayed organization name and key fingerprint before confirming.
This setup:

- installs the approval public key,
- creates hooks for the selected agent,
- starts in audit mode, and
- does not install the approval private key on your machine.

Continue with [Verify and enable enforcement](#verify-and-enable-enforcement).

### Option B: Create and manage approvals in GitHub

Use this if you want to review skills and publish signed copies:

1. Create or choose a repository that contains your skills.
2. Follow [Set up signing](APPROVAL.md).
3. Complete the setup wizard to create the GitHub signing workflow and the
   `skillseal-team.zip` package.
4. Install the package on your machine with the command printed by the wizard,
   similar to:

   ```text
   skillseal setup --bundle "~/.skillseal/exports/OWNER/REPO/skillseal-team.zip"
   ```

The signing command is named `setup organization`, but it does not require a
GitHub organization and can be used by one person.

Continue with [Verify and enable enforcement](#verify-and-enable-enforcement).

### Option C: Sign locally without GitHub

Open a terminal in your project, run `skillseal` and choose:

**Set up Skillseal** → **I do** → **Yes, set it up**.

This creates a personal approval key, connects the agents found on your computer and
starts in watch-only (audit) mode. Then choose **Review skills**. For each skill you can:

- **Read the files**, with hidden characters made visible.
- **Approve** this exact version, after you opened its important files. You answer each warning separately.
  Any later change needs a new approval. Skills with serious findings cannot be approved.
- **Skip for now.**
- **Decline** it. It moves to `~/.skillseal/removed`; nothing is deleted.

When nothing is left to review, choose **Turn on blocking** and restart your agents.

The private key stays outside the project and is never uploaded. The built-in
scanner is heuristic and does not replace manual review of instructions or
scripts.

For repeatable commands, use [Sign without GitHub Actions](ADMINISTRATION.md#sign-without-github-actions).
CA-issued certificates and Sigstore identities are also supported by advanced
setup.

<a id="step-4-connect-skillseal-to-your-agent"></a>
<a id="verify-and-enable-enforcement"></a>

## 4. Verify and enable enforcement

The start screen does these steps for you, except the restart and the last test. The
commands below are for scripts and for team setups.

### Restart and confirm the hooks

Close and reopen it. Check that it loads its Skillseal hooks: these are the
checks Skillseal runs before tool use.

- **VS Code with Copilot:** select the Copilot chat target, open `/hooks` and look for Skillseal.
- **Copilot CLI or Claude Code:** start a new session and check `/hooks`. Claude may first ask you to trust the project.
- **Codex:** open `/hooks` and approve the Skillseal entry.
- **Gemini or OpenCode:** fully restart the application.

Audit mode reports problems but does not block work yet. The setup package
installs the public key and adds it to `trusted_signers`. Existing custom
policies are not overwritten.

### Check all discovered skills

Use skills you have reviewed and signed, or approved copies from someone you
trust, including their `skill.oms.sig`
files. Open the project that contains those skills, then run:

```text
skillseal check
```

The output lists the effective trusted signers, including their public key or
certificate paths, or their Sigstore identity, issuer and any GitHub workflow
restriction. Check that these match the approvals you intend to trust.

Expected: skills show `OK`. If a skill needs approval, review it and
[run your signing workflow](APPROVAL.md#approve-another-skill), or get an approved
copy from its maintainer. **Do not edit signed files or approve unknown signers to
make an error disappear.**

When all discovered skills pass:

```text
skillseal setup enforce
```

Confirm, then restart your agent. This setting also applies to other projects
using your Skillseal setup.

**Test the hooks.** This runs every installed hook against a temporary unsigned
skill and reports project settings that switch hooks off:

```text
skillseal doctor
```

**Then test your agent once.** `doctor` cannot see whether the agent itself loads
its hooks. Create a temporary skill folder named `test-unsigned` in your
project's `.agents/skills` folder. For Claude Code, use `.claude/skills` instead.
Inside it, create `SKILL.md` containing only `This is a test.`
Ask your agent to list the project files. It should refuse with a Skillseal
message. Then delete only the temporary `test-unsigned` folder and start a fresh session.

If the agent still runs the command, do not assume blocking is working.
Check that your agent loads its Skillseal hooks, or ask for help.

### GitHub.com and hosted coding agents

Project hooks do not protect a hosted GitHub coding-agent session that does not
run the local `.github/hooks/skillseal.json` configuration. Skillseal's GitHub
workflow is a signing and merge-time approval mechanism, not currently a
runtime gate inside GitHub.com.

For GitHub Portal use:

1. Keep skill changes on a protected signing branch.
2. Require a pull-request or merge-group workflow that runs `skillseal check`.
3. Configure the workflow as a required status check in a branch ruleset or
   branch protection rule.
4. Protect the trust policy and approval workflow from unauthorized edits.

This prevents unsigned or changed skills from reaching a protected branch.
Local runtime hooks still provide separate defense for VS Code and Copilot CLI
where they are installed and supported.

## Everyday use

With hooks installed, use your agent normally. Run `skillseal check` when you
need to investigate a blocked skill. Restore an approved copy or review and sign
the updated version. If someone else manages the skills, send them the reported
reason.

For verification before the agent starts and loads skills, launch it with
Skillseal, for example:

```text
skillseal run --agent copilot -- copilot
```

Replace `copilot` with the agent you use and its command. This refuses to start
the agent if any discovered skill fails verification, even in `warn` or `audit`
mode. Launching the agent directly bypasses this startup gate; configured hooks
then provide defense in depth. This is not a sandbox and assumes skill files
aren't changed between verification and agent access.

**MCP servers.** `skillseal mcp list` shows the servers your agents can start and whether you approved
them. Approve one with `skillseal mcp approve NAME`. If you set up Skillseal before it could check MCP
servers, turn this on with `skillseal mcp on`. See
[what an approval covers](REFERENCE.md#mcp-servers).

To update a standalone installation, close your agents and rerun the original
installer command. Your Skillseal trust settings stay in place.

To update a Python-package installation, close your agents and repeat the
release-wheel command with `--force`. This replaces the isolated installation;
your Skillseal trust settings stay in place.

## Need help?

| Problem | Next step |
| --- | --- |
| Not sure whether you are protected | Run `skillseal` in your project. The first screen shows it. |
| Your agent stops with a Skillseal message | Run `skillseal` in that project and choose **Review**. |
| The screen looks garbled, or you use a screen reader | Run `skillseal menu --plain` for numbered lists. |
| `skillseal` is not found | Open a new terminal. If it still fails, rerun the installer. |
| `demo` or `setup` is not recognized | Update Skillseal. |
| `UNSIGNED` | Review and sign the skill, or obtain the complete approved copy with its signature. |
| `INVALID` | Restore an approved copy, or review and sign the changes before using them. |
| An MCP server is `NOT APPROVED` | Run `skillseal` in that project and review it. If you did not add it, remove it from the file that is shown. |
| `REVOKED` | Stop using it. Approval has been withdrawn. |
| Setup finds a different policy | Keep the existing settings. Check which setup you already use; do not overwrite it to bypass the warning. |
| Setup finds an IT-managed policy | Ask whoever manages the device. |
| No skills found | Open the project containing your skills and check their [folder location](REFERENCE.md#where-each-agent-loads-skills). |

### Where are my settings?

Setup installs them for you. You normally do not need to open or edit them.

| Machine | Default folder |
| --- | --- |
| macOS / Linux | `~/.config/skillseal` |
| Windows | `%USERPROFILE%\.config\skillseal` |

The folder contains `policy.json` and the public approval key, `approval.pub`.
Never put a private key here. Custom or IT-managed locations are shown by
`skillseal check`.

After bundle setup, `policy.json` looks like this, with the name from your package:

```json
{
  "mode": "audit",
  "allow_repo_signers": false,
  "trusted_signers": [
    {
      "name": "Your project or team name",
      "type": "public_key",
      "public_key": "approval.pub"
    }
  ],
  "revoked_skills": {}
}
```

`approval.pub` must be the matching public key from that same trusted package,
stored beside the policy. `skillseal setup enforce` changes `mode` to `enforce`
after checking your signed skills. Keep `allow_repo_signers` set to `false`:
signed skills work because their approval key is explicitly trusted, not because
repositories can choose their own signers.

If `trusted_signers` is still empty, no signer is trusted, even if a skill has a
signature. Rerun `skillseal setup --bundle "/path/to/skillseal-team.zip"` with
your trusted package, then run `skillseal check`. Installing the executable or
running `skillseal init` without a signer does not establish trust.

### Stop using Skillseal

Run `skillseal` and choose **More** → **Remove protection from an agent**, or run:

```text
skillseal uninstall copilot claude codex gemini opencode --scope user
```

Your other agent settings stay. Restart your agents afterward.
For custom policies, manual installation or other integrations, see the
[technical reference](REFERENCE.md) and [advanced administration](ADMINISTRATION.md).
