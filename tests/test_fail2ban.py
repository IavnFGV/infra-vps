import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "010-setup-fail2ban.sh"


def print_config(**env):
    result = subprocess.run(
        ["bash", str(SCRIPT), "--print-config"],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


class Fail2banConfigTests(unittest.TestCase):
    def test_sshd_jail_reads_sshd_session_from_journal(self):
        # OpenSSH >= 9.8 logs failures from the sshd-session process.
        config = print_config()
        self.assertIn("[sshd]\nenabled = true", config)
        self.assertIn("backend = systemd", config)
        self.assertIn("_COMM=sshd-session", config)

    def test_never_bans_localhost_and_vpn(self):
        config = print_config()
        self.assertIn("ignoreip = 127.0.0.1/8 ::1 10.0.0.0/24\n", config)

    def test_extra_ignoreip_and_vpn_subnet(self):
        config = print_config(VPN_SUBNET="10.8.0.0/24", FAIL2BAN_IGNOREIP="203.0.113.7")
        self.assertIn("ignoreip = 127.0.0.1/8 ::1 10.8.0.0/24 203.0.113.7\n", config)

    def test_deploy_runs_it(self):
        workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
        self.assertIn("sudo ./scripts/010-setup-fail2ban.sh", workflow)


if __name__ == "__main__":
    unittest.main()
