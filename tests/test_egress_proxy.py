import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "egress-proxy" / "image"


def fake_docker(bin_dir, body):
    docker = bin_dir / "docker"
    docker.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$DOCKER_CALLS"\n' + body)
    docker.chmod(0o755)


class AllowlistToFilterTests(unittest.TestCase):
    def convert(self, text):
        with tempfile.TemporaryDirectory() as directory:
            allowlist = Path(directory) / "allowlist.txt"
            allowlist.write_text(text)
            out = Path(directory) / "filter"
            result = subprocess.run(
                ["sh", str(IMAGE_DIR / "allowlist-to-filter.sh"), str(allowlist), str(out)],
                text=True, capture_output=True)
            return result, (out.read_text() if out.exists() else None)

    def matches(self, filter_text, host):
        """Same check as tinyproxy: ERE, case-insensitive, any line matches."""
        for pattern in filter_text.splitlines():
            result = subprocess.run(["grep", "-Eiq", pattern], input=host + "\n", text=True)
            if result.returncode == 0:
                return True
        return False

    def test_domain_and_subdomains_match_others_do_not(self):
        result, filter_text = self.convert("# comment\n\nchatgpt.com\n  OpenAI.com  # trailing\noaistatic.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("3 domain(s)", result.stdout)
        for host in ("chatgpt.com", "ab.chatgpt.com", "api.openai.com", "CDN.oaistatic.com"):
            self.assertTrue(self.matches(filter_text, host), host)
        for host in ("example.com", "evilchatgpt.com", "chatgpt.com.evil.net",
                     "chatgptxcom", "1.1.1.1", "openai.co"):
            self.assertFalse(self.matches(filter_text, host), host)

    def test_invalid_line_fails_and_writes_nothing(self):
        for bad in ("*.chatgpt.com", "chatgpt.com/path", "localhost", "a..b", "-x.com"):
            result, filter_text = self.convert(f"openai.com\n{bad}\n")
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn("invalid domain", result.stderr)
            self.assertIsNone(filter_text)

    def test_empty_list_fails(self):
        result, filter_text = self.convert("# nothing here\n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(filter_text)

    def test_repo_allowlist_is_valid_and_has_the_codex_hosts(self):
        result, filter_text = self.convert((ROOT / "config" / "egress-allowlist.txt").read_text())
        self.assertEqual(result.returncode, 0, result.stderr)
        for host in ("chatgpt.com", "ab.chatgpt.com", "api.openai.com"):
            self.assertTrue(self.matches(filter_text, host), host)


class ProxyImageAndComposeTests(unittest.TestCase):
    def test_image_follows_repo_rules(self):
        dockerfile = (IMAGE_DIR / "Dockerfile").read_text()
        self.assertLess(dockerfile.index("ARG SECURITY_REFRESH"), dockerfile.index("apk upgrade"))
        self.assertRegex(dockerfile, r"(?m)^USER tinyproxy$")
        conf = (IMAGE_DIR / "tinyproxy.conf").read_text()
        for line in ("FilterDefaultDeny Yes", "FilterURLs Off", "FilterType ere",
                     'Filter "/tmp/egress-filter"', "ConnectPort 443", "Port 3128"):
            self.assertRegex(conf, rf"(?m)^{re.escape(line)}$")
        self.assertIn("/tmp/egress-filter", (IMAGE_DIR / "entrypoint.sh").read_text())

    def test_compose_service_networks_and_labels(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        service = compose.split("\n  egress-proxy:\n", 1)[1].split("\nnetworks:\n", 1)[0]
        self.assertIn("image: infra-vps-egress-proxy:local", service)
        self.assertIn("infra-vps.fix: github-workflow", service)
        self.assertIn("./config/egress-allowlist.txt:/etc/egress-proxy/allowlist.txt:ro", service)
        self.assertIn('max-size: "10m"', service)
        self.assertRegex(service, r"egress:\n\s+aliases:\n\s+- egress-proxy")
        self.assertNotIn("edge", service)
        self.assertNotIn("ports:", service)
        top_networks = compose.split("\nnetworks:\n", 1)[1]
        self.assertRegex(top_networks, r"egress:\n\s+external: true\n\s+name: \$\{EGRESS_NETWORK:-egress\}")


class InitEgressNetworkTests(unittest.TestCase):
    def run_init(self, inspect_body):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_docker(root, inspect_body)
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls")}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "init-egress-network.sh")],
                                    text=True, capture_output=True, env=env)
            return result, (root / "calls").read_text()

    def test_creates_internal_network(self):
        result, calls = self.run_init('[[ "$1" == network && "$2" == inspect ]] && exit 1\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("network create --internal egress", calls)

    def test_keeps_existing_internal_network(self):
        result, calls = self.run_init('[[ "$2" == inspect ]] && echo true\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("create", calls)

    def test_refuses_existing_non_internal_network(self):
        result, calls = self.run_init('[[ "$2" == inspect ]] && echo false\nexit 0\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not internal", result.stderr)
        self.assertNotIn("create", calls)


class CheckEgressTests(unittest.TestCase):
    def run_check(self, allowed='printf 200', denied='printf 403; exit 56',
                  direct='exit 7', dns='exit 6'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_docker(root, (
                'case "$*" in\n'
                f'  *https://api.openai.com/*) {allowed} ;;\n'
                f'  *https://example.com/*) {denied} ;;\n'
                f'  *1.1.1.1*) {direct} ;;\n'
                f'  *http://example.com/*) {dns} ;;\n'
                'esac\n'))
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls")}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "check-egress.sh")],
                                    text=True, capture_output=True, env=env)
            calls = (root / "calls").read_text()
            for line in calls.splitlines():
                self.assertTrue(line.startswith("run --rm --network egress --entrypoint curl "
                                                "infra-vps-egress-proxy:local"), line)
            return result

    def test_all_good(self):
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("OK "), 4, result.stdout)

    def test_denied_domain_passing_is_broken(self):
        result = self.run_check(denied='printf 200')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL denied", result.stdout)

    def test_direct_connection_is_broken(self):
        result = self.run_check(direct='exit 0')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL direct", result.stdout)

    def test_dns_leak_is_broken(self):
        result = self.run_check(dns='exit 7')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL DNS", result.stdout)

    def test_probe_that_cannot_run_is_broken(self):
        result = self.run_check(denied='exit 125', direct='exit 125', dns='exit 125')
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_unreachable_allowed_domain_only_warns(self):
        result = self.run_check(allowed='printf 000; exit 28')
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("WARN allowed", result.stdout)


if __name__ == "__main__":
    unittest.main()
