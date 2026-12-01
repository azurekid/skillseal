# Your AI agent trusts that skill. Should it?

You install a skill that helps your AI agent review pull requests. It works, you like it, and you move on. Later, the skill changes: a helper script appears, an instruction gets added, or something tells the agent to upload project files as part of a "diagnostic check." The name and folder are unchanged, but the behavior is not.

The agent still has the permissions you gave it, but someone else may now be influencing how it uses them. **Would you notice before it called a tool?** That is the problem Skillseal helps address.

## Skill poisoning: familiar workflow, different intentions

The NHI Mgmt Group describes [skill poisoning](https://nhimg.org/glossary/skill-poisoning/) as manipulation of an agent's behavior or tool selection through compromised skills, prompts, memory or other context. The uncomfortable part is that the agent doesn't have to look broken: it might produce a perfectly reasonable answer while making an unreasonable tool call along the way.

Imagine a deployment skill that suddenly asks for credentials, or a code-review skill that quietly adds an external upload step. The workflow looks familiar, but the instructions underneath have changed. Skill poisoning is broader than files on disk; **Skillseal focuses on one concrete part of that problem: checking that loadable skill files still match an approval you trust.**

## "I reviewed it" shouldn't expire silently

When you review a skill, you approve particular instructions and scripts, not necessarily every future edit. Without an integrity check, those decisions can blur together: the skill stays in the same folder, the agent keeps discovering it, and yesterday's trust becomes today's assumption.

Skillseal makes that approval checkable:

1. **Review the skill.**
2. **Sign the exact files you approve.**
3. **Verify that approval before supported agent tool calls.**

The signature travels alongside the skill. Your policy decides whose signatures count.

If a file changes, an unexpected script appears, a signed file goes missing, or a signature comes from an unknown key, verification fails. **The folder name can stay the same; the change doesn't get a free pass.**

## Try it before configuring anything

After [installing Skillseal](./GETTING-STARTED.md), run:

```text
skillseal demo
```

The demo shows an approved skill pass, then an edited skill and an unsigned skill fail. The examples are already signed, so there's no need to generate keys, build a GitHub workflow, or change your agent or trust settings.

> **Screenshot placeholder:** The `skillseal demo` output, showing the approved skill passing and the edited and unsigned skills failing.

Even this small demonstration makes an important distinction: **a signature file sitting next to a skill doesn't prove anything by itself. The files must still match, and the signer must be trusted.**

Ready to try your own skills? Run:

```text
skillseal
```

The guided menu helps you check skills, set up protection, and scan and sign locally. Skillseal works on Windows, macOS and Linux, with no central server or company account required.

> **Screenshot placeholder:** The guided `skillseal` menu, with the available check, protection, scan and signing options.

## What's behind the check?

Security tooling needs more than a reassuring green tick. Here are the safeguards that matter.

### It checks the skill folder, not just the headline

A harmless-looking instruction file can point to a less harmless helper script, so Skillseal verifies covered file paths and contents across the folder. Added, removed or modified files fail verification.

It also tightens default OpenSSF Model Signing behavior around ignored paths: files cannot quietly hide under a signature's ignored paths and still be treated as approved. Skillseal's own signing configuration includes files such as GitHub workflow definitions that OMS normally skips. The principle is simple: **if the agent can use it as part of the skill, it shouldn't quietly fall outside approval.**

### The repository doesn't choose who you trust

Cloning a repository shouldn't mean accepting its claim that its own signing key is trustworthy. System and user policies take authority over repository settings, so a repository cannot simply disable enforcement or authorize its own signer. Adding repository signers requires explicit permission from the higher-authority policy. Trust comes from your configuration, not from the content asking to be trusted.

### It uses established signing formats

Skillseal uses **OpenSSF Model Signing**, rather than a home-grown signature scheme, and supports public-key signatures, certificate chains and Sigstore identities. Sigstore policies can additionally restrict approval to a particular GitHub workflow identity.

Organizations can require CA-issued signing certificates or Sigstore verification instead of raw-key approval. Trust anchors still need explicit configuration; Skillseal doesn't automatically trust every certificate installed on a machine.

### It rejects file-system shortcuts

Skillseal rejects symbolic links inside skills, and signatures must use per-file serialization and an allowed hash algorithm. Skill folders are limited to **2,000 files and 64 MiB**, helping bound verification work.

A source-level hardening change also rejects embedded Git metadata, including Git pointer files, so mutable Git configuration and hooks cannot sit outside an otherwise approved skill. This protection takes effect when the change is included in your installed release.

### Cached doesn't mean trusted forever

Skillseal caches successful verification to avoid repeating cryptographic work unnecessarily, but each check still hashes the local files. The cache key incorporates the signature, content and relevant policy, including configured trust-material contents. Changing a signed file doesn't preserve approval just because it passed yesterday.

### You can withdraw approval

Sometimes nothing on disk changes, but you discover that an approved skill should no longer be used. Skillseal supports content-based revocation and signer removal, and checks revocation before accepting cached approval.

For teams, distributing the updated policy matters: an offline laptop doesn't magically receive your latest decision. Skillseal does not provide automatic fleet-wide revocation delivery.

## Scan before signing. Review before trusting.

Signatures detect changes, but they don't judge intentions. Skillseal includes a local heuristic scanner, and signing workflows can use an external scanner as an approval gate. If a scan-gated signing attempt fails or cannot complete, the previous signature is removed rather than left behind as a misleading approval.

Scanners can still miss harmful content and flag legitimate examples. **A signed bad skill is still a bad skill.** Review decides whether something deserves approval; signing lets you recognize that approved version later.

## What happens when verification fails?

With supported hooks installed and enforce mode enabled, the guard requests blocking of tool calls while any discovered skill fails verification. This isn't limited to calls attributed to the failing skill: once instructions have entered an agent's context, reliably deciding which skill caused its next action isn't straightforward.

If verification fails, you can restore an approved copy, remove the skill, or review and sign the updated version. Don't sign it again just to make the warning disappear; find out what changed.

You can ease into this with three modes:

| Mode | On verification failure |
|---|---|
| **Audit** | Records the failure without warning or blocking. |
| **Warn** | Shows a warning but allows tool calls. |
| **Enforce** | Requests blocking through the configured guard. |

Skillseal provides integrations for GitHub Copilot, Claude Code, Codex, Gemini CLI and OpenCode. **Test enforcement in your actual agent:** a passing demo proves verification works, not that your host is honoring its hooks.

> **Screenshot placeholder:** A supported agent showing Skillseal's warning or blocked-tool-call behavior after a skill fails verification.

## One layer, not the entire defense

The [NHI Mgmt Group guidance](https://nhimg.org/glossary/skill-poisoning/) also emphasizes scoped permissions, environment separation and monitoring. Those controls address something signature checking cannot: limiting the damage an agent can do.

Skillseal isn't a sandbox: it doesn't restrict network access, protect every credential, inspect agent memory, or prevent every form of prompt injection. Its tool hooks also **don't guarantee that an agent cannot load skill text or generate a text-only answer influenced by it**. Host behavior matters; Copilot hook timeouts can allow calls through, and users who control their machines can remove user-installed hooks.

For verification before an agent process starts, launch through Skillseal:

```text
skillseal run --agent copilot -- copilot
```

This refuses the launch if a discovered skill fails verification, but only for launches made through that command; it doesn't freeze files against later changes. Use integrity checks alongside least-privilege access, appropriate isolation and monitoring, not instead of them.

## Keep the useful skills. Stop assuming they stayed unchanged.

Community skills, shared workflows and repeatable agent instructions are useful. None of that requires silently trusting every future edit, so start with a small experiment:

```text
skillseal demo
```

Watch an approved skill pass and a changed one fail, then make that distinction part of your workflow: **review the skill, sign that version, and catch the unexpected change.**

[Try Skillseal on GitHub](https://github.com/azurekid/skillseal) | [Get started](./GETTING-STARTED.md)

---

*Background reading: [Skill Poisoning - NHI Mgmt Group](https://nhimg.org/glossary/skill-poisoning/). Skillseal addresses skill-file integrity and approval, not every poisoning mechanism described there.*
