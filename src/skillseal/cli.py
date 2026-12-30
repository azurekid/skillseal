"""skillseal command line."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import SKILL_FILE, __version__, cache
from .agentlens import scan_agentlens_batched
from .discover import AGENTS, discover, session_dirs
from .doctor import FAIL, diagnose, managed, project_overrides
from .hooks import run_hook
from .mcp import check_all
from .install import default_exe as _default_exe, install, uninstall
from .policy import GITHUB_ISSUER, MODES, Policy, PolicyError, load_policy, repo_policy_path, user_policy_path
from .scan import (RULES, SEVERITIES, Finding, ScanConfig, ScanError, extract_indicators, finalize, load_config,
                   scan_exceeds_threshold, scan_file, scan_skill)
from .sign import SignError, content_digest, remove_signature, run_scanner, sign_skill
from .text import printable
from .verify import Result, _walk, verify_skill


def _display_path(value: str) -> str:
    path = Path(value)
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def _mode_description(mode: str) -> str:
    return {
        "enforce": "configured guards request blocking tool calls when a skill fails verification",
        "warn": "shows a warning when a skill fails verification, but allows tool calls",
        "audit": "logs verification results without warning or blocking tool calls",
    }[mode]


def _print_check(results: list[Result], policy: Policy, agents: list[str]) -> None:
    print("Skillseal / Skill verification")
    print()
    print(f"  Mode:     {policy.mode} - {_mode_description(policy.mode)}")
    print(f"  Policy:   {', '.join(_display_path(p) for p in policy.sources) or 'Not configured'}")
    print(f"  Signers:  {len(policy.signers)} trusted")
    print(f"  Agents:   {', '.join(agents)}")
    if policy.require_ca_issued:
        print("  Trust:    CA-issued signing certificates or Sigstore required; raw keys rejected")
    print()
    if policy.signers:
        print("Trusted signers")
        for signer in policy.signers:
            print(f"  {signer.name} ({signer.type})")
            if signer.type == "sigstore":
                print(f"    Identity: {signer.identity}")
                print(f"    Issuer: {signer.issuer}")
                if signer.github_workflow:
                    print(f"    GitHub workflow: {signer.github_workflow}")
            elif signer.type == "public_key":
                print(f"    Public key: {_display_path(signer.public_key)}")
            elif signer.type == "certificate":
                for certificate in signer.certificate_chain:
                    print(f"    Certificate: {_display_path(certificate)}")
        print()
    if not policy.signers:
        print("Warning: No trusted signers configured.")
        print("  Configure your organization's trust policy before enabling enforcement.")
        print()
    failed = [r for r in results if not r.ok]
    verified = [r for r in results if r.ok]
    for title, group in (("Needs approval", failed), ("Verified", verified)):
        if not group:
            continue
        print(f"{title} ({len(group)})")
        for r in group:
            _print_result(r)
        print()
    noun = "skill" if len(results) == 1 else "skills"
    print(f"Summary: {len(results)} {noun}, {len(verified)} verified, {len(failed)} need approval.")
    if not results:
        print("No skills found in the selected agents' skill folders.")
    elif failed:
        print("Next: remove unapproved skills or have them reviewed and signed.")
    else:
        print("All discovered skills have a valid signature from a trusted signer.")


def _print_result(result: Result) -> None:
    label = "OK" if result.ok else result.status.upper()
    print(f"  {label}  {printable(_display_path(result.path))}")
    if result.signer:
        print(f"    Signer: {result.signer}")
    for reason in result.reasons[:20]:
        print(f"    - {printable(reason)}")
    if len(result.reasons) > 20:
        print(f"    ... {len(result.reasons) - 20} more reasons (use --json to see all)")


def _print_results(results: list[Result], as_json: bool) -> None:
    if as_json:
        print(json.dumps([r.to_dict() for r in results], indent=2))
        return
    for r in results:
        _print_result(r)


def cmd_init(a) -> int:
    path = repo_policy_path(Path(a.project).resolve()) if a.scope == "repo" else user_policy_path()
    if path.exists() and not a.force:
        print(f"{path} exists; use --force to overwrite", file=sys.stderr)
        return 1
    signers = []
    if a.github_workflow:
        for caller in a.github_workflow:
            identity = f"https://github.com/{caller}"
            signer = {
                "name": "approval workflow",
                "type": "sigstore",
                "identity": f"https://github.com/{a.reusable_workflow}" if a.reusable_workflow else identity,
                "issuer": GITHUB_ISSUER,
            }
            if a.reusable_workflow:
                signer["github_workflow"] = identity
            signers.append(signer)
    elif a.reusable_workflow:
        raise PolicyError("--reusable-workflow requires --github-workflow to restrict the caller")
    if a.require_ca_issued and a.public_key:
        raise PolicyError("--require-ca-issued cannot authorize --public-key; use --certificate-chain or Sigstore")
    for identity in a.identity or []:
        signers.append({"name": "sigstore identity", "type": "sigstore", "identity": identity, "issuer": a.issuer})
    if a.public_key:
        signers.append({"name": "public key", "type": "public_key", "public_key": str(Path(a.public_key).resolve())})
    if a.certificate_chain:
        signers.append({"name": "certificate", "type": "certificate", "certificate_chain": [str(Path(c).resolve()) for c in a.certificate_chain]})
    policy = {"mode": a.mode, "trusted_signers": signers}
    if a.require_ca_issued:
        policy["require_ca_issued"] = True
    if a.scope == "user":
        policy["allow_repo_signers"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
    print(f"Created policy: {path}")
    print(f"  Trusted signers: {len(signers)}")
    print(f"  Mode: {a.mode} - {_mode_description(a.mode)}")
    if not signers:
        print(
            "Warning: No trusted signers are configured. Add a signer before enabling enforcement; "
            "otherwise every skill will fail verification.",
            file=sys.stderr,
        )
    return 0


def cmd_sign(a) -> int:
    scanner = a.scan or os.environ.get("SKILLSEAL_SCANNER")
    failed = 0
    for d in a.dirs:
        skill = Path(d)
        try:
            if scanner:
                try:
                    scanned = content_digest(skill)
                    ok, out = run_scanner(scanner, skill)
                    if ok and content_digest(skill) != scanned:
                        raise SignError("skill files changed while they were being scanned; not signing")
                except SignError:
                    remove_signature(skill)
                    raise
                if not ok:
                    remove_signature(skill)
                    print(f"[BLOCKED] {skill}: scanner reported findings, not signing\n{out[-4000:]}", file=sys.stderr)
                    failed += 1
                    continue
            elif not a.no_scan:
                print("error: pass --scan CMD (or SKILLSEAL_SCANNER), or --no-scan to sign without a scan gate", file=sys.stderr)
                return 2
            sig = sign_skill(
                skill,
                method=a.method,
                private_key=Path(a.private_key) if a.private_key else None,
                signing_certificate=Path(a.signing_certificate) if a.signing_certificate else None,
                certificate_chain=[Path(c) for c in a.certificate_chain or []],
                identity_token=a.identity_token,
                use_staging=a.staging,
            )
            print(f"[SIGNED] {sig}")
        except SignError as exc:
            print(f"[ERROR] {skill}: {exc}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0


def cmd_scan(a) -> int:
    from .intel import AbuseCh, feed_findings, load_feed

    # Configuration problems are errors before any skill is scanned or uploaded.
    config = load_config(Path(a.config)) if a.config else ScanConfig()
    feeds = [load_feed(path) for path in (*config.ioc_feeds, *(Path(f) for f in a.ioc_feed or []))]
    online = AbuseCh.from_env() if a.threat_intel == "abusech" else None
    source = "AgentLens" if a.agentlens_url else "heuristic"
    if feeds or online:
        source += " or threat-intel"

    skills = [Path(directory) for directory in a.dirs]
    # One AgentLens upload for all skills (shared across scanner calls inside the action).
    remote = scan_agentlens_batched(skills, a.agentlens_url) if a.agentlens_url else {}

    failed = False
    errors = False
    report = []
    everything: list[Finding] = []
    for skill in skills:
        try:
            if a.agentlens_url:
                result = remote[skill]
                if isinstance(result, ScanError):
                    raise result
                findings = list(result.findings)
                # Every file is still covered: what AgentLens did not inspect is scanned locally.
                for relative in result.uninspected:
                    findings += scan_file(skill / relative, config)
                if result.uninspected:
                    names = ", ".join(result.uninspected[:5]) + (" ..." if len(result.uninspected) > 5 else "")
                    findings.append(Finding(skill / SKILL_FILE, 0, "LOW",
                                            f"SS402 {len(result.uninspected)} {RULES['SS402']}: {names}", "SS402"))
            else:
                findings = scan_skill(skill, config)
            if feeds or online:
                indicators = extract_indicators(skill)
                findings += feed_findings(indicators, feeds)
                if online:
                    findings += online.findings(indicators, config)
            findings = finalize(skill, findings, config)
        except ScanError as exc:
            print(f"[ERROR] {printable(exc)}", file=sys.stderr)
            report.append({"skill": str(skill), "error": str(exc), "findings": []})
            errors = True
            continue
        report.append({"skill": str(skill), "findings": [f.to_dict() for f in findings]})
        everything += findings
        failed = failed or scan_exceeds_threshold(findings, a.fail_on)
        if a.json:
            continue
        if not findings:
            print(f"[CLEAN] {printable(skill)}: no {source} findings")
            continue
        for finding in findings:
            label = f"SUPPRESSED {finding.severity}" if finding.suppressed else finding.severity
            line = f"[{label}] {printable(finding.path)}:{finding.line}: {printable(finding.description)} [fp:{finding.fingerprint}]"
            print(line + (f" - {finding.suppressed}" if finding.suppressed else ""))
        active = [f for f in findings if not f.suppressed]
        print(f"[SUMMARY] {printable(skill)}: {len(active)} finding(s), {len(findings) - len(active)} suppressed; "
              f"blocking at {a.fail_on}: {'yes' if scan_exceeds_threshold(findings, a.fail_on) else 'no'}")
    if a.json:
        print(json.dumps(report, indent=2))
    if a.sarif:
        from .sarif import to_sarif

        Path(a.sarif).write_text(json.dumps(to_sarif(everything), indent=2) + "\n", encoding="utf-8")
    if errors:
        return 2
    return 1 if failed else 0


def cmd_verify(a) -> int:
    policy = load_policy(project=Path.cwd(), explicit=Path(a.policy) if a.policy else None)
    results = [verify_skill(Path(d), policy, use_cache=not a.no_cache) for d in a.dirs]
    _print_results(results, a.json)
    return 0 if all(r.ok for r in results) else 1


def cmd_digest(a) -> int:
    failed = False
    for directory in a.dirs:
        skill = Path(directory)
        try:
            if not (skill / SKILL_FILE).is_file() or (skill / SKILL_FILE).is_symlink():
                raise ValueError(f"no regular {SKILL_FILE} in {skill}")
            files, problems = _walk(skill)
            if problems:
                raise ValueError("; ".join(problems))
            print(f"{cache.skill_digest(skill, files)}  {skill}")
        except (OSError, ValueError) as exc:
            print(f"[ERROR] {skill}: {exc}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def _print_servers(servers: list) -> None:
    from .mcp import summary

    print("MCP servers")
    for checked in servers:
        server = checked.server
        print(f"  [{'OK' if checked.ok else 'NOT APPROVED'}] {printable(server.name)}: {summary(server)}")
        print(f"    {printable(_display_path(str(server.source)))}" + ("" if checked.ok else f"\n    {printable(checked.why, 600)}"))
    print()


def cmd_mcp(a) -> int:
    from .setup import SetupError

    try:
        return _mcp(a)
    except (SetupError, EOFError) as exc:
        print(f"error: {exc or 'no answer'}", file=sys.stderr)
        return 2


def _mcp(a) -> int:
    from . import mcp

    if a.action in ("on", "off"):
        mcp.set_checking(a.action == "on")
        print("MCP servers are now checked." if a.action == "on" else "MCP servers are no longer checked. Your approvals are kept.")
        return 0
    cwd = Path(a.cwd).resolve()
    policy = load_policy(project=cwd)
    servers = mcp.check_all([x for x in AGENTS if x != "openclaw"], [cwd], policy)
    if a.action == "list":
        if a.json:
            rows = [{**c.to_dict(), "summary": mcp.summary(c.server), "warnings": [w.text for w in mcp.warnings(c.server)],
                     "digest_anywhere": "" if c.server.problem else mcp.digests(c.server)[1]} for c in servers]
            print(json.dumps({"checked": policy.check_mcp_servers, "servers": rows}, indent=2))
        elif servers:
            _print_servers(servers)
        else:
            print("No MCP servers found.")
        if not policy.check_mcp_servers and not a.json:
            print("MCP servers are not checked yet. To turn that on: skillseal mcp on")
        return 0
    if not a.name:
        raise PolicyError(f"Name the MCP server to {a.action}. See: skillseal mcp list")
    wanted = [c for c in servers if a.name in (c.server.name, c.digest) and (a.action == "withdraw") == c.ok]
    if len(wanted) != 1:
        raise PolicyError(f"{len(wanted)} matching MCP servers. " + ("Use the digest from: skillseal mcp list --json" if wanted else
                          "See: skillseal mcp list"))
    checked = wanted[0]
    if a.action == "withdraw":
        mcp.withdraw(checked)
        print(f"{printable(a.name)} is no longer approved.")
        return 0
    found = mcp.warnings(checked.server)
    print(f"{printable(checked.server.name)}, from {printable(_display_path(str(checked.server.source)))}")
    for label, value in mcp.details(checked.server) if not checked.server.problem else ():
        print(f"  {label}: {value}")
    print(f"  {printable(checked.why, 600)}")
    for warning in found:
        print(f"  [{warning.severity}] {warning.text}" + (f" ({printable(warning.place)})" if warning.place else ""))
    if a.anywhere:
        print("  This approval counts in every folder, whatever program is there.")
    if not a.yes:
        from .setup import _confirm

        _confirm("Approve exactly this?", False)
    mcp.approve(checked, a.anywhere)
    print("Approved." + ("" if policy.check_mcp_servers else " MCP servers are not checked yet. To turn that on: skillseal mcp on"))
    return 0


def cmd_check(a) -> int:
    cwd = Path(a.cwd).resolve()
    policy = load_policy(project=cwd, explicit=Path(a.policy) if a.policy else None)
    agents = a.agent or list(AGENTS)
    skills = discover(agents, cwd, policy.skill_roots, nested=True)
    results = [verify_skill(s, policy, use_cache=not a.no_cache) for s in skills]
    servers = check_all(agents, [cwd], policy) if policy.check_mcp_servers else []
    if a.json:
        rows = [r.to_dict() for r in results] + [{**c.to_dict(), "type": "mcp-server", "path": str(c.server.source), "ok": c.ok} for c in servers]
        print(json.dumps(rows, indent=2))
    else:
        _print_check(results, policy, agents)
        if servers:
            _print_servers(servers)
    # Not part of the result: signatures are fine, but the hooks may never run here.
    for reason in dict.fromkeys(r for agent in agents if not managed(agent) for r in project_overrides(agent, [cwd])):
        print(f"Warning: this project weakens the guard: {printable(reason)}", file=sys.stderr)
    return 0 if all(r.ok for r in results) and all(c.ok for c in servers) else 1


def cmd_run(a) -> int:
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not command:
        print("error: provide the agent command after --", file=sys.stderr)
        return 2
    cwd = Path(a.cwd).resolve()
    try:
        policy = load_policy(project=cwd, explicit=Path(a.policy) if a.policy else None)
        skills = discover([a.agent], cwd, policy.skill_roots, nested=True)
        results = [verify_skill(skill, policy, use_cache=False) for skill in skills]
        servers = check_all([a.agent], session_dirs(a.agent, cwd), policy) if policy.check_mcp_servers else []
    except (OSError, PolicyError, ValueError) as exc:
        print(f"skillseal: cannot verify skills and MCP servers; refusing to start command ({exc})", file=sys.stderr)
        return 2

    failures = [result for result in results if not result.ok]
    unapproved = [c for c in servers if not c.ok]
    if failures or unapproved:
        print("skillseal: refusing to start command; pre-launch verification failed:", file=sys.stderr)
        for result in failures:
            _print_result(result)
        if unapproved:
            _print_servers(unapproved)
        return 1

    weakened = [] if managed(a.agent) else project_overrides(a.agent, session_dirs(a.agent, cwd))
    if weakened:
        print("skillseal: refusing to start command; this project weakens the guard:", file=sys.stderr)
        for reason in weakened:
            print(f"  - {printable(reason)}", file=sys.stderr)
        return 1

    print(f"skillseal: pre-launch verification passed ({len(results)} skills" + (f", {len(servers)} MCP servers)" if servers else ")"), file=sys.stderr)
    try:
        return subprocess.run(command, cwd=cwd, check=False).returncode
    except OSError as exc:
        print(f"skillseal: could not start {command[0]!r}: {exc}", file=sys.stderr)
        return 127


def cmd_doctor(a) -> int:
    checks = diagnose(a.agent or [x for x in AGENTS if x != "openclaw"], Path(a.project).resolve(), bool(a.agent))
    if a.json:
        print(json.dumps([c.__dict__ for c in checks], indent=2))
    else:
        for check in checks:
            print(f"{check.level:4}  {printable(check.title)}")
            if check.detail:
                print(f"      {printable(check.detail)}")
        failed = sum(c.level == FAIL for c in checks)
        print(f"\n{failed} problem(s) found." if failed else
              "\nThe installed hooks work. Restart your agent if you just installed them.")
    return 1 if any(c.level == FAIL for c in checks) else 0


def cmd_hook(a) -> int:
    return run_hook(a.agent, a.event or "", sys.stdin.read())


def cmd_install(a) -> int:
    project = Path(a.project).resolve()
    exe = a.exe or _default_exe()
    if exe == "skillseal":
        print("warning: skillseal is not on PATH; hooks will call plain 'skillseal' (pass --exe /full/path)", file=sys.stderr)
    for agent in a.agents:
        paths, note = install(agent, a.scope, project, exe=exe)
        for p in paths:
            print(f"[{agent}] wrote {p}")
        if note:
            print(f"[{agent}] {note}")
    print(f"hooks call: {exe}")
    return 0


def cmd_uninstall(a) -> int:
    project = Path(a.project).resolve()
    for agent in a.agents:
        touched = uninstall(agent, a.scope, project)
        print(f"[{agent}] " + (", ".join(f"cleaned {p}" for p in touched) if touched else f"nothing installed ({a.scope} scope)"))
    return 0


def cmd_demo(a) -> int:
    from .setup import demo

    return demo()


def cmd_menu(a) -> int:
    from .menu import run_menu

    return run_menu(plain=getattr(a, "plain", False))


def cmd_status(a) -> int:
    from .status import LABELS, collect

    now = collect(Path(a.project))
    if a.json:
        print(json.dumps(now.to_dict(), indent=2))
        return 0
    print(f"Project:  {printable(_display_path(str(now.project)))}")
    print(f"Approval: {'cannot be used: ' + printable(now.error) if now.error else now.policy.mode if now.configured else 'not set up'}")
    for agent in now.agents:
        print(f"{LABELS[agent.name]}: {agent.state}")
    print(f"Skills:   {len(now.skills)} found, {len(now.waiting)} waiting for approval")
    if now.servers:
        print(f"MCP:      {len(now.servers)} servers found, " + (f"{len(now.waiting_servers)} waiting for approval"
              if now.policy.check_mcp_servers else "not checked"))
    print(f"Next:     {now.next}" + ("" if now.next == "nothing" else "  (run: skillseal)"))
    return 0


def cmd_editor(a) -> int:
    from .editor import run

    return run()


def cmd_setup(a) -> int:
    from .setup import SETUP_AGENTS, _answer, enable_enforcement, join_team, organization

    if a.action == "organization":
        if a.bundle or a.agent != "copilot":
            raise PolicyError("Organization setup creates the public team package. Select --bundle and --agent during developer setup instead.")
        return organization(Path(a.project), a.name, a.repository, a.branch, a.upload_secret, a.yes,
                            private_key=Path(a.private_key) if a.private_key else None, personal=not a.no_personal_approvals)
    if a.name or a.repository or a.upload_secret or a.private_key or a.no_personal_approvals or a.branch != "main":
        raise PolicyError("--name, --repository, --branch, --private-key, --no-personal-approvals and --upload-secret belong to setup organization.")
    if a.bundle and a.action == "enforce":
        raise PolicyError("Use setup --bundle to join a team, or setup enforce to enable blocking; not both.")
    agent = _answer(a.agent, "Choose your agent: " + ", ".join(SETUP_AGENTS), "copilot")
    if agent not in SETUP_AGENTS:
        raise PolicyError("Choose one of: " + ", ".join(SETUP_AGENTS))
    if a.action == "enforce":
        return enable_enforcement(agent, a.yes, Path(a.project).resolve())
    bundle = _answer(a.bundle, "Path to the team package your administrator sent")
    exe = _default_exe()
    if exe == "skillseal":
        raise PolicyError("Skillseal is not on PATH. Open a new terminal after installation, then retry setup.")
    return join_team(Path(bundle).expanduser(), agent, exe, a.yes, Path(a.project).resolve())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skillseal", description="Skillseal, part of AgentLens (https://agentlens.fyi): only run agent skills that were approved and signed.")
    p.add_argument("--version", action="version", version=f"skillseal {__version__}")
    sub = p.add_subparsers(dest="cmd")
    p.set_defaults(func=cmd_menu)

    s = sub.add_parser("menu", help="open the start screen (same as skillseal without a command)")
    s.add_argument("--plain", action="store_true", help="numbered lists instead of arrow keys, for example for screen readers")
    s.set_defaults(func=cmd_menu)

    s = sub.add_parser("status", help="show what is protected, which skills need approval and the next step")
    s.add_argument("--project", default=".")
    s.add_argument("--json", action="store_true", help="machine-readable, for editors and scripts")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("editor", help="interface for editor extensions (reads a JSON request on stdin)")
    s.set_defaults(func=cmd_editor)

    s = sub.add_parser("demo", help="try signed starter skills without changing your settings")
    s.set_defaults(func=cmd_demo)

    s = sub.add_parser("setup", help="guided team onboarding, repository preparation, or enforcement")
    s.add_argument("action", nargs="?", choices=["organization", "enforce"])
    s.add_argument("--bundle", help="public team ZIP received through a trusted channel")
    s.add_argument("--agent", default="copilot", choices=["copilot", "claude", "codex", "gemini", "opencode"],
                   help="agent to configure (default: copilot)")
    s.add_argument("--project", default=".", help="project/repository directory (default: current folder)")
    s.add_argument("--name", help="organization display name")
    s.add_argument("--repository", help="GitHub signing repository, OWNER/REPO")
    s.add_argument("--branch", default="main", help="reviewed signing branch (default: main)")
    s.add_argument("--upload-secret", action="store_true", help="upload a new approval key using authenticated GitHub CLI")
    s.add_argument("--no-personal-approvals", action="store_true", help="team members cannot approve skills for their own computer")
    s.add_argument("--private-key", help="reuse the original EC P-256 private key outside Git; preserve an existing workflow and secret")
    s.add_argument("--yes", action="store_true", help="explicitly approve displayed trust/configuration changes without prompting")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("init", help="create a trust policy")
    s.add_argument("--scope", choices=["user", "repo"], default="user")
    s.add_argument("--project", default=".")
    s.add_argument("--mode", choices=MODES, default="enforce",
                   help=(
                       "how verification failures are handled: enforce requests blocking, "
                       "warn allows with a warning, audit logs without warning or blocking "
                       "(default: enforce)"
                   ))
    s.add_argument("--github-workflow", action="append", metavar="OWNER/REPO/.github/workflows/FILE.yml@REF",
                   help="trust this GitHub Actions workflow; repeat for additional repositories")
    s.add_argument("--reusable-workflow", metavar="OWNER/REPO/.github/workflows/FILE.yml@REF",
                   help="shared reusable signing workflow identity; every --github-workflow entry restricts a caller")
    s.add_argument("--identity", action="append", help="trust this Sigstore certificate identity (needs --issuer); repeat for more")
    s.add_argument("--issuer", default=GITHUB_ISSUER)
    s.add_argument("--public-key", help="trust an EC public key (PEM)")
    s.add_argument("--require-ca-issued", action="store_true",
                   help="require CA-issued signing certificates or Sigstore; reject raw keys and self-issued leaf certificates")
    s.add_argument("--certificate-chain", nargs="+", help="trust a certificate chain, for example nv-agent-root-cert.pem")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("sign", help="scan, then sign skill folders (writes skill.oms.sig)")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--scan", help="scanner command; exit 0 = clean. {path} is replaced by the skill folder")
    s.add_argument("--no-scan", action="store_true", help="sign without a scan gate")
    s.add_argument("--method", choices=["sigstore", "key", "certificate"], default="sigstore")
    s.add_argument("--private-key")
    s.add_argument("--signing-certificate")
    s.add_argument("--certificate-chain", nargs="+")
    s.add_argument("--identity-token", help="explicit OIDC token for Sigstore")
    s.add_argument("--staging", action="store_true", help="use Sigstore staging (testing only)")
    s.set_defaults(func=cmd_sign)

    s = sub.add_parser("scan", help="scan skill folders locally or explicitly upload to AgentLens")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--fail-on", choices=SEVERITIES, default="MEDIUM",
                   help="exit 1 when an unsuppressed finding at or above this severity is found (default: MEDIUM)")
    s.add_argument("--config", metavar="JSON",
                   help="reviewer-maintained scan config: trusted_domains, severity_overrides, suppressions, ioc_feeds")
    s.add_argument("--ioc-feed", action="append", metavar="FILE",
                   help="local threat-intel indicator list (domains, IPs, CIDRs, URLs, SHA-256); repeatable; "
                        "matches are CRITICAL and nothing is uploaded")
    s.add_argument("--threat-intel", choices=["abusech"],
                   help="opt in to abuse.ch lookups (URLhaus, ThreatFox, MalwareBazaar) with ABUSECH_AUTH_KEY; "
                        "sends hostnames, URLs and file hashes, never file contents")
    s.add_argument("--json", action="store_true", help="print findings, fingerprints and suppressions as JSON")
    s.add_argument("--sarif", metavar="FILE", help="also write findings as SARIF 2.1.0, for example for GitHub code scanning")
    s.add_argument("--agentlens-url", metavar="HTTPS_URL",
                   help="opt in to uploading skill files to this AgentLens base URL; review its retention policy first")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("verify", help="verify skill folders against the policy")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--policy")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-cache", action="store_true")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("digest", help="print portable skill content digests for policy revocation")
    s.add_argument("dirs", nargs="+")
    s.set_defaults(func=cmd_digest)

    s = sub.add_parser("check", help="find every skill and MCP server your agents can load and verify it")
    s.add_argument("--agent", action="append", choices=AGENTS)
    s.add_argument("--cwd", default=".")
    s.add_argument("--policy")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-cache", action="store_true")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("mcp", help="list, approve or withdraw MCP servers, or turn checking them on or off")
    s.add_argument("action", choices=["list", "approve", "withdraw", "on", "off"])
    s.add_argument("name", nargs="?", help="name of the server, or its digest if several have that name")
    s.add_argument("--cwd", default=".")
    s.add_argument("--json", action="store_true", help="with list: machine-readable, with digests for a team policy")
    s.add_argument("--anywhere", action="store_true", help="with approve: also count in other folders, for a program that a project brings along")
    s.add_argument("--yes", action="store_true", help="with approve: do not ask")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("doctor", help="run the installed hooks against an unsigned test skill and find what weakens them")
    s.add_argument("--agent", action="append", choices=[x for x in AGENTS if x != "openclaw"],
                   help="agent that must be guarded; repeatable (default: every agent found)")
    s.add_argument("--project", default=".", help="project whose settings are checked (default: current folder)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("run", help="verify skills before starting an agent command")
    s.add_argument("--agent", required=True, choices=AGENTS, help="agent whose skills will be verified")
    s.add_argument("--cwd", default=".", help="project/repository directory (default: current folder)")
    s.add_argument("--policy", help="explicit trust policy file")
    s.add_argument("command", nargs=argparse.REMAINDER, help="agent command and arguments, after --")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("hook", help="hook entry point (reads the agent's JSON on stdin)")
    s.add_argument("agent", choices=AGENTS)
    s.add_argument("event", nargs="?")
    s.set_defaults(func=cmd_hook)

    s = sub.add_parser("install", help="register skillseal hooks in agent configs")
    s.add_argument("agents", nargs="+", choices=AGENTS)
    s.add_argument("--scope", choices=["project", "user"], default="project")
    s.add_argument("--project", default=".")
    s.add_argument("--exe", help="command used inside hooks (default: absolute path of skillseal on PATH)")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("uninstall", help="remove skillseal hooks from agent configs")
    s.add_argument("agents", nargs="+", choices=AGENTS)
    s.add_argument("--scope", choices=["project", "user"], default="project")
    s.add_argument("--project", default=".")
    s.set_defaults(func=cmd_uninstall)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return 2
    except ScanError as exc:
        print(f"scan error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if args.cmd not in (None, "menu", "setup", "demo"):
            raise
        if args.cmd in (None, "menu"):
            print("Menu closed. Saved keys and completed changes remain in place.", file=sys.stderr)
            return 130
        print("Cancelled. Any saved approval-key backup remains available; no further changes will be made.",
              file=sys.stderr)
        return 130
    except (OSError, ValueError, EOFError, SignError) as exc:
        if args.cmd not in (None, "menu", "setup", "demo"):
            raise
        if args.cmd in (None, "menu"):
            print(f"Menu ended: {str(exc) or 'Input ended. Saved keys and completed changes remain in place.'}", file=sys.stderr)
        else:
            print(f"Setup could not finish: {exc or 'Input ended before setup was confirmed.'}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
