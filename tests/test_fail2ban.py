import configparser
import os
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "010-setup-fail2ban.sh"


def run_script(*args, **env):
    env.setdefault("SERVER_IPS", "")
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def print_config(**env):
    return run_script("--print-config", **env)


def filter_regexes(name):
    """failregex/ignoreregex of a filter as Python regexes (<HOST> -> group)."""
    parser = configparser.RawConfigParser()
    parser.read_string(run_script("--print-filter", name))
    section = parser["Definition"]

    def expand(value):
        value = re.sub(r"%\((\w+)\)s", lambda m: section[m.group(1)], value)
        return re.compile(value.replace("<HOST>", r"(?P<host>\S+)")) if value else None

    return expand(section["failregex"]), expand(section.get("ignoreregex", ""))


def line(request, status, ip="203.0.113.7"):
    return (
        f'{ip} - - [10/Dec/2026:22:21:41 +0000] "{request}" {status} 146 "-" '
        '"Mozilla/5.0" host="x" upstream="-" rt="0.000" urt="-"'
    )


def counts(name, log_line):
    fail, ignore = filter_regexes(name)
    if ignore and ignore.search(log_line):
        return False
    match = fail.search(log_line)
    return bool(match) and match.group("host") == "203.0.113.7"


class Fail2banConfigTests(unittest.TestCase):
    def test_sshd_jail_reads_sshd_session_from_journal(self):
        # OpenSSH >= 9.8 logs failures from the sshd-session process.
        config = print_config()
        self.assertIn("[sshd]\nenabled = true", config)
        self.assertIn("backend = systemd", config)
        self.assertIn("_COMM=sshd-session", config)

    def test_never_bans_localhost_vpn_docker_and_telegram(self):
        config = print_config()
        self.assertIn(
            "ignoreip = 127.0.0.1/8 ::1 10.0.0.0/24 172.16.0.0/12 "
            "149.154.160.0/20 91.108.4.0/22\n",
            config,
        )

    def test_extra_ignoreip_vpn_subnet_and_server_ips(self):
        config = print_config(
            VPN_SUBNET="10.8.0.0/24",
            FAIL2BAN_IGNOREIP="198.51.100.9",
            SERVER_IPS="192.0.2.10/32 2001:db8::1/64",
        )
        self.assertIn(
            "ignoreip = 127.0.0.1/8 ::1 10.8.0.0/24 172.16.0.0/12 "
            "192.0.2.10/32 2001:db8::1/64 149.154.160.0/20 91.108.4.0/22 "
            "198.51.100.9\n",
            config,
        )

    def test_nginx_jails_ban_in_docker_user(self):
        parser = configparser.RawConfigParser()
        parser.read_string(print_config())
        for jail in ("nginx-scan", "nginx-4xx"):
            section = parser[jail]
            self.assertEqual(section["enabled"], "true")
            self.assertEqual(section["logpath"], "/var/log/infra-vps-nginx/access.log")
            self.assertEqual(section["filter"], f"infra-vps-{jail}")
            self.assertEqual(section["banaction"], "iptables[type=multiport]")
            # Not a banaction argument: jail.conf's action_ overrides that with
            # chain="%(chain)s" (INPUT), a bug seen live on the first deploy.
            self.assertEqual(section["chain"], "DOCKER-USER")
            self.assertEqual(section["port"], "80,443")
        # sshd keeps the default nftables action.
        self.assertEqual(parser["sshd"]["banaction"], "nftables")

    def test_scan_filter(self):
        self.assertTrue(counts("nginx-scan", line("GET /.env HTTP/1.1", 404)))
        self.assertTrue(counts("nginx-scan", line("GET /api/.git/config HTTP/1.1", 404)))
        self.assertTrue(counts("nginx-scan", line("POST /wp-login.php?a=1 HTTP/1.1", 404)))
        self.assertTrue(counts("nginx-scan", line(
            "GET /boaform/adminformLogout//boaform/admin/login.asp HTTP/1.0", 404)))
        # A real answer or a scan-looking query string is not a scan.
        self.assertFalse(counts("nginx-scan", line("GET /.env HTTP/1.1", 200)))
        self.assertFalse(counts("nginx-scan", line("GET /search?q=.env HTTP/1.1", 404)))
        self.assertFalse(counts("nginx-scan", line("GET /app/index.html HTTP/2.0", 404)))

    def test_4xx_filter(self):
        self.assertTrue(counts("nginx-4xx", line("GET /nope HTTP/1.1", 404)))
        self.assertTrue(counts("nginx-4xx", line(r"\x16\x03\x01\x00\xCA", 400)))
        self.assertFalse(counts("nginx-4xx", line("GET /api/me HTTP/1.1", 401)))
        self.assertFalse(counts("nginx-4xx", line("GET /api/me HTTP/1.1", 429)))
        self.assertFalse(counts("nginx-4xx", line("GET /ok HTTP/1.1", 200)))
        self.assertFalse(counts("nginx-4xx", line(
            "GET /.well-known/acme-challenge/abc HTTP/1.1", 404)))
        self.assertFalse(counts("nginx-4xx", line("GET /favicon.ico HTTP/1.1", 404)))
        self.assertFalse(counts("nginx-4xx", line(
            "GET /_matrix/client/v3/room_keys/version HTTP/1.1", 404)))
        self.assertTrue(counts("nginx-4xx", line("GET /_matrix/other HTTP/1.1", 404)))

    def test_nginx_writes_the_log_fail2ban_reads(self):
        nginx_conf = (ROOT / "nginx" / "nginx.conf").read_text()
        compose = (ROOT / "docker-compose.yml").read_text()
        self.assertIn("access_log /var/log/nginx-host/access.log main;", nginx_conf)
        self.assertIn("- /var/log/infra-vps-nginx:/var/log/nginx-host\n", compose)

    def test_fail2ban_log_rotates_in_place_for_ops_agent(self):
        """ops-agent bind-mounts fail2ban.log as a file: rotation must keep the inode."""
        import tempfile
        ubuntu = (
            "/var/log/fail2ban.log {\n\n    weekly\n    rotate 4\n    notifempty\n"
            "    postrotate\n\tfail2ban-client flushlogs 1>/dev/null\n    endscript\n\n"
            "    # create 640 fail2ban adm\n    create 640 root adm\n}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fail2ban"
            path.write_text(ubuntu)
            self.assertEqual(run_script("--fix-logrotate", str(path)).strip(), "changed")
            fixed = path.read_text()
            self.assertEqual(run_script("--fix-logrotate", str(path)), "")
            self.assertEqual(path.read_text(), fixed)
        active = [l.strip() for l in fixed.splitlines() if l.strip() and not l.strip().startswith("#")]
        self.assertIn("copytruncate", active)
        self.assertFalse([l for l in active if l.startswith("create")])
        self.assertIn("# create 640 fail2ban adm", fixed)
        self.assertIn("fail2ban-client flushlogs", fixed)
        self.assertTrue(fixed.startswith("/var/log/fail2ban.log {\n    copytruncate\n"))

    def test_deploy_runs_it(self):
        workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
        self.assertIn("sudo ./scripts/010-setup-fail2ban.sh", workflow)


if __name__ == "__main__":
    unittest.main()
