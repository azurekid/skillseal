# Skillseal user guide

[Overview](README.md) | [Get started](GETTING-STARTED.md) | [Technical reference](REFERENCE.md)

This guide shows every step on screen, from installing Skillseal to blocking skills you
did not approve. You don't need technical knowledge, an account or a server.

**What is a skill?** A folder with instructions that your AI agent follows. Skills are
useful, but anyone can write one, and a harmful skill can make your agent do harmful things.
Skillseal lets you approve the skills you trust. If a skill is new or has changed, you
find out before your agent uses it.

**What is an MCP server?** A program or online service that gives your agent extra tools, such as
access to your mail or issue tracker. Skillseal asks you to approve those too.

**Do you use VS Code?** Then start with the [extension](#the-easiest-way-vs-code). Otherwise, follow
the steps:

1. [Install](#1-install)
2. [Set up](#2-set-up)
3. [Review your skills](#3-review-your-skills)
4. [Turn on blocking](#4-turn-on-blocking)
5. [Check your agent once](#5-check-your-agent-once)
6. [When your agent stops](#6-when-your-agent-stops)

[Other tasks](#other-tasks) and [questions](#questions) are at the end.

## The easiest way: VS Code

[Install the Skillseal extension](README.md#vs-code) in VS Code. It contains everything, so there is
nothing else to download.

1. Click the shield in the bar on the left, then **Protect My Agents**.

   ![VS Code with the Skillseal panel and the button "Protect My Agents".](docs/images/vscode-setup.png)

2. Read what will change and choose **Protect**. Then close and reopen your agents.

   ![The question "Protect Claude Code and GitHub Copilot?" with a list of what will change.](docs/images/vscode-confirm-setup.png)

3. Click a skill to read it. Suspicious lines are underlined. Then approve it with ✓, or decline it with
   the button next to that. You can only approve a skill after you opened its important files.

   ![A skill with an underlined warning in the editor, and the skills to review on the left.](docs/images/vscode-review.png)

   Is there a warning? Then you see the line and what can go wrong. Choose **I Expected This** only if
   you know why the skill needs it. With **I Am Not Sure**, nothing is approved.

   ![The question "Downloads a program and runs it immediately. Did you expect this?" with the line from the skill and what can go wrong. "I Am Not Sure" is selected.](docs/images/vscode-warning.png)

4. Do the same for MCP servers. You see what each one runs or connects to before you approve it.

   ![The question "Approve the MCP server issue-tracker?" with its command and a hidden key. "Open Its Settings" is selected.](docs/images/vscode-mcp-approve.png)

5. When nothing is left to review, choose **Turn on blocking**.

Then [check your agent once](#5-check-your-agent-once). Your agents are also protected outside
VS Code, and when VS Code is closed. To stop, see
[how to uninstall](vscode/README.md#uninstall).

The rest of this guide shows the same steps in a terminal.

## 1. Install

Open a terminal, paste one line and press Enter.

**Windows** (open the Start menu and type *PowerShell*):

```powershell
irm https://raw.githubusercontent.com/azurekid/skillseal/main/install.ps1 | iex
```

**Mac or Linux** (on a Mac, open the app *Terminal*):

```bash
curl -fsSL https://raw.githubusercontent.com/azurekid/skillseal/main/install.sh | sh
```

Skillseal opens when the installation is done. For other computers, use the
[Python package](GETTING-STARTED.md#alternative-python-package).

## 2. Set up

![First start: "Not set up yet. Found on this computer: Claude Code and GitHub Copilot." The option "Set up Skillseal" is selected.](docs/images/first-start.png)

Skillseal shows which AI agents it found. The recommended step is already selected, so
**press Enter**.

| Key | What it does |
| --- | --- |
| ↑ and ↓ | Move to another option |
| Enter | Choose the selected option |
| Esc | Go back |

![The question "Who decides which skills are safe?" with the options "I do", "My team, and I received a setup file" and "My team, and I manage the approvals".](docs/images/who-decides.png)

Choose **I do** if you use Skillseal for yourself. Did someone send you a file named
`skillseal-team.zip`? Then choose **My team, and I received a setup file**.

![A summary titled "This is what will happen", followed by "Continue?" with "Yes, set it up" selected.](docs/images/confirm-setup.png)

You first see what will change. Nothing is written until you choose **Yes, set it up**.
Skillseal then tests every agent it connected.

Now **close and reopen your agents**, so they load the check. In Codex, also type `/hooks`
and approve Skillseal.

## 3. Review your skills

To open Skillseal again, open a terminal in your project folder and type `skillseal`.

![Status screen: both agents are "watching only, does not block yet" and "3 of 3 skills need your approval". "Review 3 skills" is selected.](docs/images/watching.png)

Skillseal is only watching now. Nothing is blocked yet. Choose **Review skills** to go
through them one at a time.

![Review of the skill commit-messages: "New: you have not approved this skill" and "No warnings found". It must be read before it can be approved. Options: read the files, skip, decline, stop.](docs/images/review.png)

Start with **Read the files** and choose a file to see its text. Hidden characters are
made visible.

![The text of SKILL.md on screen, with instructions for writing commit messages.](docs/images/read-file.png)

Under **What is in it** you see what Skillseal found, such as programs, commands and internet addresses.
**Approve** appears after you opened the important files: the instructions, any programs, and everything
with a finding. After a change, you only need the instructions and what changed.

Ask yourself: *does this do what I expect, and nothing else?* Then choose:

| Choice | When |
| --- | --- |
| **Approve** | You read it, understand it and trust its maker. Your approval is for this exact version. |
| **Skip for now** | You are not sure yet. Ask someone who knows. |
| **Decline** | You don't want it. Your agents can no longer use it. It moves to the folder `.skillseal/removed` in your home folder, so you can still get it back. If the same version returns, Skillseal tells you that you declined it. |

### When you see a warning

![Review of the skill deploy-website with the warning "Downloads a program and runs it immediately, SKILL.md line 10".](docs/images/warning.png)

A warning is not always bad: some good skills download a tool. If you choose **Approve**, Skillseal asks
about every warning separately. You see the line and what can go wrong.

![The question "Did you expect this, and do you trust the maker?" with the line that downloads a program. "No, or I am not sure" is selected.](docs/images/warning-question.png)

If you are not sure about one of them, the skill is not approved.

### When Skillseal refuses

![Review of the skill pdf-tools: "Tells the agent to ignore its own instructions" and "Skillseal will not approve this". There is no option to approve.](docs/images/refused.png)

This skill promises PDF tools, but tells the agent to ignore its instructions and to hide
that from you. You cannot approve a skill with a finding this serious. Choose **Decline**,
or ask its maker for a fixed version.

> **No warnings does not mean safe.** The check recognizes known tricks. Only you know what
> a skill should do.

### Review your MCP servers

Does your agent use MCP servers? Then choose **Review MCP servers**. If you already used an older
version of Skillseal, first choose **Check MCP servers too**.

![Review of the MCP server issue-tracker: it runs "npx -y issue-tracker-mcp", and a key is shown as "(hidden)". Two warnings. Options: approve, skip, how do I remove it, stop.](docs/images/mcp-review.png)

You see what the server runs or connects to, and which file it comes from. Ask yourself:
*do I know who made this, and did I add it?* A server that a project brings along deserves extra care.

| Warning | What you can do |
| --- | --- |
| Can download a newer version by itself | Put an exact version in the command, such as `name@1.2.3`. |
| Has a password or key written in a file of the project | Take it out of the file. Anyone who has the project can read it. |
| Sends data without encryption | Use an address that starts with `https://`. |

Skillseal does not look at what the server does. **Only approve a server if you trust its maker.**

## 4. Turn on blocking

When nothing is left to review, Skillseal offers the last step.

![The question "Turn on blocking?" with the explanation that agents stop when they find a skill or MCP server you did not approve, in every project on this computer.](docs/images/turn-on-blocking.png)

Choose **Yes, turn it on**, then close and reopen your agents. This is the result:

![Status screen: Claude Code and GitHub Copilot are "protected", 2 skills are approved, and "Everything is set."](docs/images/protected.png)

## 5. Check your agent once

Skillseal tests its own check, but it cannot see whether your agent loads it. Test that
once yourself:

1. In your project, create the folder `.agents/skills/test-unsigned`. For Claude Code, use
   `.claude/skills/test-unsigned`.
2. In that folder, create a file `SKILL.md` with the text `This is a test.`
3. Ask your agent to list the files in the project. It should stop with a Skillseal message.
4. Delete the folder `test-unsigned`.

Does the agent list the files anyway? Then **blocking does not work yet**. Close the agent
completely, open it again and repeat the test. If it still fails, see
[Restart and confirm the hooks](GETTING-STARTED.md#restart-and-confirm-the-hooks).

## 6. When your agent stops

Your agent stops when a skill or MCP server is new or has changed. You see a message like this:

```text
skillseal: 1 skill not approved (unsigned, changed, revoked or untrusted signer):
  - .../my-project/.claude/skills/commit-messages: invalid: Personal local key: changed: SKILL.md
To review and approve: run skillseal in a terminal in this project, or open the Skillseal panel in VS Code.
```

Open a terminal in that project, type `skillseal` and choose **Review 1 skill**.

![Review of the skill commit-messages: "It is different from the approved version: changed SKILL.md", and also "No warnings found".](docs/images/changed.png)

- **You changed or updated the skill yourself?** Read it and approve the new version.
- **You don't know why it changed?** Don't approve it. Restore the old version or remove the
  skill.

In this example, someone added a line that uploads your files to a website. The check
reports no warnings, but it does show that the skill changed. That is why reading it matters.

## Other tasks

Choose **More** on the first screen.

![The More menu, with options such as "Open another project", "Protect more agents", "Turn blocking off" and "Remove protection from an agent".](docs/images/more.png)

| I want to | Choose |
| --- | --- |
| Look at a different project | **Open another project** |
| Add an agent I installed later | **Protect more agents** |
| Work without blocking for a while | **Turn blocking off** |
| Approve skills only, not MCP servers | **Stop checking MCP servers** |
| Stop using Skillseal with an agent | **Remove protection from an agent** |
| Approve skills for my team | **Prepare team approvals on GitHub** ([guide](APPROVAL.md)) |

**Update Skillseal:** close your agents and run the install line again. Your approvals and
settings stay.

## Questions

**Are my files uploaded?** No. Reviewing and approving happen on your computer.

**Why can't I approve a skill?** It has a serious finding, you have not opened its important files yet, or
your organization decides which skills are approved. The screen tells you which.

**Can I approve all skills at once?** No. You would approve something that you have not seen.

**Do I have to approve a skill again after an update?** Yes. An approval is only for the
version you reviewed.

**Do I have to approve an MCP server again?** Yes, when its command, settings or address changes, or a
file of the project that it names. You are not asked when an online server changes behind the same
address, because Skillseal cannot see that.

**What is the approval key?** A file that proves an approval is yours. It is in the folder
`.skillseal-authorities` in your home folder. Never share it: whoever has it can approve
skills on your computer.

**Does this make my agent completely safe?** No. Skillseal checks whether you approved the
skills and MCP servers your agent uses. It does not check whether an approved skill or MCP server is good, and some
projects can switch the check off. To find out, open `skillseal` in a project before you use
your agent there. See [honest limits](REFERENCE.md#honest-limits).

**The screen looks strange, or I use a screen reader.** Type `skillseal menu --plain` for
numbered lists.

**`skillseal` is not found.** Open a new terminal and try again. More solutions are in
[Need help?](GETTING-STARTED.md#need-help)
