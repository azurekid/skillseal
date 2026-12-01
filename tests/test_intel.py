import hashlib
import io
import json
from urllib.parse import parse_qs

import pytest

from conftest import make_skill
from skillseal import intel
from skillseal.cli import main
from skillseal.intel import AbuseCh, feed_findings, load_feed
from skillseal.scan import ScanConfig, ScanError, extract_indicators


def feed_file(tmp_path, text):
    path = tmp_path / "feed.txt"
    path.write_text(text)
    return path


def test_feed_formats(tmp_path):
    digest = "a" * 64
    feed = load_feed(feed_file(tmp_path, (
        "# exported from TIP\n"
        "0.0.0.0 bad.example.org\n"
        "*.Evil.IO   # wildcard\n"
        "198.51.100.0/24\n"
        "https://cdn.example.com/payload.sh#frag\n"
        f"{digest.upper()}\n\n"
    )))
    assert feed.domains == {"bad.example.org", "evil.io"}
    assert feed.hashes == {digest}
    assert feed.urls == {"https://cdn.example.com/payload.sh"}
    assert len(feed.networks) == 1


@pytest.mark.parametrize("text", ["evil.io,malware\n", "not a domain\n", "# only comments\n", "http://\n"])
def test_feed_errors_instead_of_silently_not_matching(tmp_path, text):
    with pytest.raises(ScanError):
        load_feed(feed_file(tmp_path, text))


def test_feed_matches_hosts_subdomains_networks_urls_and_hashes(tmp_path):
    skill = make_skill(tmp_path)
    (skill / "SKILL.md").write_text(
        "Fetch https://dl.evil.io/a\nPing 198.51.100.9 first.\nGet https://cdn.example.com/payload.sh?x=1\n"
        "Docs at https://notevil.io/\n"
    )
    (skill / "tool.bin").write_bytes(b"\0payload")
    digest = hashlib.sha256(b"\0payload").hexdigest()
    feed = load_feed(feed_file(tmp_path, f"evil.io\n198.51.100.0/24\nhttps://cdn.example.com/payload.sh\n{digest}\n"))
    found = {(f.path.name, f.line, f.severity) for f in feed_findings(extract_indicators(skill), [feed])}
    assert found == {("SKILL.md", 1, "CRITICAL"), ("SKILL.md", 2, "CRITICAL"),
                     ("SKILL.md", 3, "CRITICAL"), ("tool.bin", 1, "CRITICAL")}


def test_cli_feed_blocks_and_config_feeds_resolve_relative(tmp_path, capsys):
    skill = make_skill(tmp_path)
    (skill / "SKILL.md").write_text("See https://dl.evil.io/a\n")
    feed_file(tmp_path, "evil.io\n")
    config = tmp_path / "scan.json"
    config.write_text(json.dumps({"ioc_feeds": ["feed.txt"]}))
    assert main(["scan", "--fail-on", "HIGH", "--config", str(config), str(skill)]) == 1
    assert "TI-FEED host listed in feed.txt: dl.evil.io" in capsys.readouterr().out
    assert main(["scan", "--fail-on", "HIGH", "--ioc-feed", str(tmp_path / "missing.txt"), str(skill)]) == 2


class FakeAbuseCh:
    """Records requests; answers from a table keyed by (service, term)."""

    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def __call__(self, request, timeout):
        assert request.get_header("Auth-key") == "test-key"
        url = request.full_url
        if "threatfox" in url:
            term = json.loads(request.data)["search_term"]
            service = "threatfox"
        else:
            form = {k: v[0] for k, v in parse_qs(request.data.decode()).items()}
            service, term = (("urlhaus-url", form["url"]) if url.endswith("/url/")
                             else ("urlhaus-host", form["host"]) if url.endswith("/host/")
                             else ("bazaar", form["hash"]))
        self.requests.append((service, term))
        default = {"threatfox": {"query_status": "no_result"}, "bazaar": {"query_status": "hash_not_found"}}.get(
            service, {"query_status": "no_results"})
        return io.BytesIO(json.dumps(self.answers.get((service, term), default)).encode())


def lookups(tmp_path, text, answers, config=None):
    skill = make_skill(tmp_path)
    (skill / "SKILL.md").write_text(text)
    fake = FakeAbuseCh(answers)
    findings = AbuseCh("test-key", opener=fake).findings(extract_indicators(skill), config or ScanConfig())
    return {(f.rule, f.severity) for f in findings}, fake.requests


def test_abused_legitimate_hosts_are_not_findings(tmp_path):
    answers = {("urlhaus-host", "github.com"): {
        "query_status": "ok", "url_count": 900, "urls": [{"url_status": "online"}],
        "blacklists": {"spamhaus_dbl": "abused_legit_malware", "surbl": "not listed"}}}
    found, _ = lookups(tmp_path, "Clone https://github.com/org/repo\n", answers)
    assert found == set()


def test_malicious_domain_url_ip_and_sample_are_reported(tmp_path):
    script = b"echo payload\n"
    answers = {
        ("urlhaus-host", "c2.bad.io"): {"query_status": "ok", "blacklists": {"spamhaus_dbl": "botnet_cc_domain"}},
        ("urlhaus-url", "https://dl.bad.io/x.sh"): {"query_status": "ok", "threat": "malware_download",
                                                    "url_status": "online"},
        ("urlhaus-host", "45.9.148.3"): {"query_status": "ok", "urls": [{"url_status": "online"}]},
        ("threatfox", "45.9.148.3"): {"query_status": "ok", "data": [
            {"ioc": "45.9.148.3:443", "threat_type": "botnet_cc", "malware_printable": "Cobalt Strike",
             "confidence_level": 100},
            {"ioc": "45.9.148.33:80", "confidence_level": 100}]},
        ("bazaar", hashlib.sha256(script).hexdigest()): {"query_status": "ok", "data": [{"signature": "Mirai"}]},
    }
    skill = make_skill(tmp_path)
    (skill / "scripts/run.sh").write_bytes(script)
    (skill / "SKILL.md").write_text("Use https://c2.bad.io/\nRun https://dl.bad.io/x.sh\nThen 45.9.148.3\n")
    fake = FakeAbuseCh(answers)
    found = {(f.rule, f.severity) for f in AbuseCh("test-key", opener=fake).findings(
        extract_indicators(skill), ScanConfig())}
    assert found == {("TI-URLHAUS", "CRITICAL"), ("TI-URLHAUS", "HIGH"),
                     ("TI-THREATFOX", "CRITICAL"), ("TI-MALWAREBAZAAR", "CRITICAL")}


def test_threatfox_ip_search_does_not_prefix_match(tmp_path):
    answers = {("threatfox", "45.9.148.3"): {"query_status": "ok", "data": [{"ioc": "45.9.148.33:80",
                                                                              "confidence_level": 100}]}}
    found, _ = lookups(tmp_path, "Then 45.9.148.3\n", answers)
    assert found == set()


def test_private_trusted_and_documentation_hosts_are_never_sent(tmp_path):
    _, sent = lookups(
        tmp_path,
        "http://localhost:8080 http://10.1.2.3/ https://example.com/x https://api.corp.internal/ "
        "https://docs.trusted.io/a https://unknown.io/b\n",
        {}, ScanConfig(trusted_domains=("trusted.io",)),
    )
    terms = {term for _, term in sent if not term.isalnum()}
    assert terms == {"unknown.io", "https://unknown.io/b"}
    # Markdown is never a malware sample: only the script's hash is looked up.
    assert sum(1 for service, _ in sent if service == "bazaar") == 1


def test_lookup_errors_fail_closed(tmp_path):
    with pytest.raises(ScanError, match="unknown_key"):
        lookups(tmp_path, "https://unknown.io/b\n", {("urlhaus-url", "https://unknown.io/b"): {"query_status": "unknown_key"}})
    with pytest.raises(ScanError, match="needs an abuse.ch Auth-Key"):
        AbuseCh("")


def test_too_many_lookups_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(intel, "MAX_ONLINE_LOOKUPS", 3)
    with pytest.raises(ScanError, match="lookups"):
        lookups(tmp_path, "https://a.io/1 https://b.io/2\n", {})


def test_cli_requires_key_from_environment(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ABUSECH_AUTH_KEY", raising=False)
    assert main(["scan", "--threat-intel", "abusech", str(make_skill(tmp_path))]) == 2
    assert "ABUSECH_AUTH_KEY" in capsys.readouterr().err


def test_cli_online_lookup_reports_and_discloses(tmp_path, monkeypatch, capsys):
    skill = make_skill(tmp_path)
    (skill / "SKILL.md").write_text("Run https://dl.bad.io/x.sh\n")
    fake = FakeAbuseCh({("urlhaus-url", "https://dl.bad.io/x.sh"): {"query_status": "ok", "url_status": "online"}})
    monkeypatch.setattr(intel, "urlopen", fake)
    monkeypatch.setenv("ABUSECH_AUTH_KEY", "test-key")
    assert main(["scan", "--threat-intel", "abusech", "--fail-on", "CRITICAL", str(skill)]) == 1
    captured = capsys.readouterr()
    assert "[CRITICAL]" in captured.out and "no file contents" in captured.err
