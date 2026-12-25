import importlib.util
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

    def test_entrypoint_turns_egress_domains_into_the_filter(self):
        entrypoint = (IMAGE_DIR / "entrypoint.sh").read_text()
        self.assertIn("EGRESS_DOMAINS", entrypoint)
        self.assertIn("set -euf", entrypoint)
        self.assertIn("/tmp/egress-filter", entrypoint)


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

    def test_static_compose_has_no_egress_service(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        self.assertNotIn("\n  egress-proxy:", compose)
        self.assertNotIn("egress-allowlist", compose)


def load_profiles_module():
    spec = importlib.util.spec_from_file_location("egress_profiles", ROOT / "scripts" / "egress-profiles.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


profiles_mod = load_profiles_module()


class EgressProfilesTests(unittest.TestCase):
    TWO = ("# top comment\n"
           "englishbot:   # comment\n"
           "  - chatgpt.com\n"
           "  - OpenAI.com  # trailing\n"
           "\n"
           "ops-agent:\n"
           "  - openrouter.ai\n")

    def test_parses_profiles_in_order(self):
        self.assertEqual(profiles_mod.parse(self.TWO),
                         {"englishbot": ["chatgpt.com", "openai.com"], "ops-agent": ["openrouter.ai"]})

    def test_rejects_bad_files(self):
        cases = {
            "codex:\n  - *.chatgpt.com\n": "invalid domain",
            "codex:\n  - https://chatgpt.com\n": "invalid domain",
            "codex:\n  - localhost\n": "invalid domain",
            "codex:\n": "has no domains",
            "codex:\n  - a.com\nops:\n": "has no domains",
            "# nothing\n": "no profiles",
            "  - a.com\ncodex:\n  - b.com\n": "before any profile",
            "codex:\n  - a.com\ncodex:\n  - b.com\n": "listed twice",
            "Codex:\n  - a.com\n": "invalid profile name",
            "co_dex:\n  - a.com\n": "invalid profile name",
            "codex: [a.com]\n": "expected",
            "codex:\n  a.com\n": "expected",
            "codex:\n  - a.com b.com\n": "expected",
            "codex:\n  - a.com\n  nested:\n": "expected",
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(profiles_mod.ConfigError) as error:
                    profiles_mod.parse(text)
                self.assertIn(message, str(error.exception))

    def test_one_naming_rule_for_every_profile(self):
        self.assertEqual((profiles_mod.network("report-hub"), profiles_mod.service("report-hub")),
                         ("egress-report-hub", "egress-proxy-report-hub"))
        self.assertEqual((profiles_mod.network("ops-agent"), profiles_mod.service("ops-agent")),
                         ("egress-ops-agent", "egress-proxy-ops-agent"))

    def test_list_has_own_and_foreign_test_hosts(self):
        lines = profiles_mod.list_lines(profiles_mod.parse(self.TWO))
        self.assertEqual(lines, [
            "englishbot\tegress-englishbot\tegress-proxy-englishbot\tchatgpt.com\topenrouter.ai",
            "ops-agent\tegress-ops-agent\tegress-proxy-ops-agent\topenrouter.ai\tchatgpt.com",
        ])

    def test_foreign_host_skips_domains_the_profile_also_allows(self):
        profiles = {"a": ["openai.com", "x.org"], "b": ["api.openai.com", "openai.com", "y.org"],
                    "solo": ["z.org"]}
        self.assertEqual(profiles_mod.foreign_host(profiles, "a"), "y.org")
        self.assertEqual(profiles_mod.foreign_host({"solo": ["z.org"]}, "solo"), "-")

    def test_generated_compose_one_isolated_proxy_per_profile(self):
        compose = profiles_mod.compose(profiles_mod.parse(self.TWO))
        services = compose.split("\nnetworks:\n")[0]
        blocks = {}
        for block in services.split("\n  # Only way out of network")[1:]:
            name = re.search(r"(?m)^  (\S+):$", block).group(1)
            blocks[name] = block
        self.assertEqual(sorted(blocks), ["egress-proxy-englishbot", "egress-proxy-ops-agent"])
        for name, network, profile, domains in (
                ("egress-proxy-englishbot", "egress-englishbot", "englishbot", "chatgpt.com openai.com"),
                ("egress-proxy-ops-agent", "egress-ops-agent", "ops-agent", "openrouter.ai")):
            block = blocks[name]
            self.assertIn("image: infra-vps-egress-proxy:local", block)
            self.assertIn("context: ./egress-proxy/image", block)
            self.assertIn("infra-vps.fix: github-workflow", block)
            self.assertIn("infra-vps.fix.workflow: deploy.yml", block)
            self.assertIn(f"infra-vps.egress-profile: {profile}", block)
            self.assertIn(f'EGRESS_DOMAINS: "{domains}"', block)
            self.assertIn("read_only: true", block)
            self.assertIn("cap_drop: [ALL]", block)
            self.assertIn('max-size: "10m"', block)
            # its own network with the common alias + the internet side, nothing else
            nets = block.split("    networks:\n", 1)[1]
            self.assertRegex(nets, rf"^      {re.escape(network)}:\n        aliases:\n          - egress-proxy\n")
            self.assertEqual(re.findall(r"(?m)^      (\S+):", nets), [network, "default"])
            self.assertNotIn("edge", block)
            self.assertNotIn("ports:", block)
        top = compose.split("\nnetworks:\n", 1)[1]
        self.assertIn("  egress-englishbot:\n    external: true\n    name: egress-englishbot\n", top)
        self.assertIn("  egress-ops-agent:\n    external: true\n    name: egress-ops-agent\n", top)

    def test_repo_config_has_one_profile_per_service(self):
        profiles = profiles_mod.parse((ROOT / "config" / "egress.yml").read_text())
        for service in ("englishbot-artist", "report-hub-codex"):
            self.assertTrue(profiles_mod.allowed(profiles[service], "ab.chatgpt.com"), service)
            self.assertTrue(profiles_mod.allowed(profiles[service], "api.openai.com"), service)
        self.assertNotIn("codex", profiles)
        self.assertIn("ops-agent", profiles)
        # never open Telegram to an agent's proxy (an injected agent could post secrets):
        # only the ops-agent relay and busy-chat's admin bot (they hold their token,
        # no agent) have it, and nothing else
        telegram = ("ops-agent-relay", "busy-chat-admin-bot")
        for name, domains in profiles.items():
            if name not in telegram:
                self.assertFalse(profiles_mod.allowed(domains, "api.telegram.org"), name)
        for name in telegram:
            self.assertEqual(profiles[name], ["api.telegram.org"])
        # the agent's profile: models only, not OpenAI's upload domains
        self.assertEqual(profiles["ops-agent"], ["openrouter.ai", "chatgpt.com", "auth.openai.com"])

    def test_cli_compose_and_list(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "egress.yml"
            config.write_text(self.TWO)
            out = Path(directory) / "compose.yml"
            script = str(ROOT / "scripts" / "egress-profiles.py")
            result = subprocess.run(["python3", script, "--config", str(config), "compose", str(out)],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("egress-proxy-ops-agent:", out.read_text())
            result = subprocess.run(["python3", script, "--config", str(config), "list"],
                                    text=True, capture_output=True)
            self.assertEqual(len(result.stdout.splitlines()), 2)
            config.write_text("codex:\n  - bad_domain\n")
            out.unlink()
            result = subprocess.run(["python3", script, "--config", str(config), "compose", str(out)],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid domain", result.stderr)
            self.assertFalse(out.exists())


class InitEgressNetworkTests(unittest.TestCase):
    def run_init(self, inspect_body):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_docker(root, inspect_body)
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls")}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "init-egress-network.sh"), "egress-x"],
                                    text=True, capture_output=True, env=env)
            return result, (root / "calls").read_text()

    def test_creates_internal_network(self):
        result, calls = self.run_init('[[ "$1" == network && "$2" == inspect ]] && exit 1\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("network create --internal egress-x", calls)

    def test_new_profile_network_gets_the_profile_label(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_docker(root, '[[ "$2" == inspect ]] && exit 1\nexit 0\n')
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls")}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "init-egress-network.sh"),
                                     "egress-ops-agent", "ops-agent"],
                                    text=True, capture_output=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("network create --internal --label infra-vps.egress-profile=ops-agent "
                          "egress-ops-agent", (root / "calls").read_text())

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
    CONFIG = "englishbot:\n  - chatgpt.com\n  - openai.com\nops-agent:\n  - openrouter.ai\n"
    DEFAULTS = {
        "https://chatgpt.com/": "printf 200",
        "https://openrouter.ai/": "printf 200",
        "https://example.com/": "printf 403; exit 56",
        "https://1.1.1.1/": "exit 7",
        "http://example.com/": "exit 6",
    }

    def run_check(self, overrides=None, config=CONFIG):
        """overrides: {"<network> <url>": shell}; own domain of a profile -> 200,
        a domain of the other profile -> 403 unless overridden."""
        overrides = overrides or {}
        cases = []
        for network, own, foreign in (("egress-englishbot", "chatgpt.com", "openrouter.ai"),
                                      ("egress-ops-agent", "openrouter.ai", "chatgpt.com")):
            cases.append((f"{network} https://{foreign}/", "printf 403; exit 56"))
            for url, body in self.DEFAULTS.items():
                if url != f"https://{foreign}/":
                    cases.append((f"{network} {url}", body))
        cases = [(key, overrides.get(key, body)) for key, body in cases]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "egress.yml").write_text(config)
            fake_docker(root, (
                'net=""; prev=""\n'
                'for arg in "$@"; do [[ "$prev" == --network ]] && net="$arg"; prev="$arg"; done\n'
                'case "$net ${@: -1}" in\n'
                + "".join(f'  "{key}") {body} ;;\n' for key, body in cases)
                + '  *) echo "unexpected probe" >&2; exit 99 ;;\n'
                'esac\n'))
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls"), "EGRESS_CONFIG": str(root / "egress.yml")}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "check-egress.sh")],
                                    text=True, capture_output=True, env=env)
            calls = (root / "calls").read_text() if (root / "calls").exists() else ""
            for line in calls.splitlines():
                self.assertRegex(line, r"^run --rm --network egress-(englishbot|ops-agent) --entrypoint curl "
                                       r"infra-vps-egress-proxy:local ")
            return result, calls

    def test_all_good_for_every_profile(self):
        result, calls = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("OK "), 10, result.stdout)
        self.assertIn("OK   [ops-agent on egress-ops-agent] https://chatgpt.com/ via proxy: 403", result.stdout)
        self.assertIn("OK   [englishbot on egress-englishbot] https://openrouter.ai/ via proxy: 403", result.stdout)
        self.assertNotIn("unexpected", result.stderr)

    def test_other_profiles_domain_passing_is_broken(self):
        result, _ = self.run_check({"egress-ops-agent https://chatgpt.com/": "printf 200"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL [ops-agent on egress-ops-agent] https://chatgpt.com/", result.stdout)

    def test_denied_domain_passing_is_broken(self):
        result, _ = self.run_check({"egress-englishbot https://example.com/": "printf 200"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL [englishbot on egress-englishbot] https://example.com/", result.stdout)

    def test_direct_connection_is_broken(self):
        result, _ = self.run_check({"egress-ops-agent https://1.1.1.1/": "exit 0"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL [ops-agent on egress-ops-agent] direct", result.stdout)

    def test_dns_leak_is_broken(self):
        result, _ = self.run_check({"egress-englishbot http://example.com/": "exit 7"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL [englishbot on egress-englishbot] DNS", result.stdout)

    def test_probe_that_cannot_run_is_broken(self):
        result, _ = self.run_check({f"egress-englishbot {url}": "exit 125" for url in self.DEFAULTS})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_unreachable_allowed_domain_only_warns(self):
        result, _ = self.run_check({"egress-ops-agent https://openrouter.ai/": "printf 000; exit 28"})
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("WARN [ops-agent on egress-ops-agent] own", result.stdout)

    def test_single_profile_has_no_cross_check(self):
        result, calls = self.run_check(config="englishbot:\n  - chatgpt.com\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("OK "), 4, result.stdout)
        self.assertNotIn("egress-ops-agent", calls)

    def test_invalid_config_is_broken(self):
        result, _ = self.run_check(config="englishbot:\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("has no domains", result.stderr)


class PruneEgressProfilesTests(unittest.TestCase):
    def run_prune(self, profiles, containers="", networks="", attached=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_docker(root, (
                'case "$1 $2" in\n'
                '  "ps -a") printf "$PS_OUT" ;;\n'
                '  "network ls") printf "$NET_OUT" ;;\n'
                '  "network inspect") printf "$ATTACHED" ;;\n'
                'esac\n'))
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "DOCKER_CALLS": str(root / "calls"), "PS_OUT": containers,
                   "NET_OUT": networks, "ATTACHED": attached}
            result = subprocess.run(["bash", str(ROOT / "scripts" / "prune-egress-profiles.sh"), *profiles],
                                    text=True, capture_output=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result, (root / "calls").read_text()

    def test_removes_proxy_and_free_network_of_a_removed_profile(self):
        result, calls = self.run_prune(
            ["codex"],
            containers=r"aaa\tcodex\tinfra-vps-egress-proxy-1\nbbb\tops-agent\tinfra-vps-egress-proxy-ops-agent-1\n",
            networks=r"egress-ops-agent\tops-agent\n")
        self.assertIn("rm -f bbb", calls)
        self.assertNotIn("rm -f aaa", calls)
        self.assertIn("network rm egress-ops-agent", calls)
        self.assertIn("label=infra-vps.egress-profile", calls)

    def test_keeps_network_with_attached_containers_and_warns(self):
        result, calls = self.run_prune(
            ["codex"], networks=r"egress-ops-agent\tops-agent\n", attached="ops-agent-1 ")
        self.assertNotIn("network rm", calls)
        self.assertIn("WARNING", result.stdout)
        self.assertIn("ops-agent-1", result.stdout)

    def test_keeps_current_profiles(self):
        result, calls = self.run_prune(
            ["codex", "ops-agent"],
            containers=r"bbb\tops-agent\tinfra-vps-egress-proxy-ops-agent-1\n",
            networks=r"egress-ops-agent\tops-agent\n")
        self.assertNotIn("rm -f", calls)
        self.assertNotIn("network rm", calls)


if __name__ == "__main__":
    unittest.main()
