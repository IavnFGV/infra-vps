import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "011-setup-cloud-init-hotplug.sh"
CLOUD_INIT = "90-cloud-init-hook-hotplug.rules"
OURS = "91-infra-vps-cloud-init-veth.rules"

# What cloud-init writes on Hetzner: HOTPLUG_UDEV_RULES_TEMPLATE
# (cc_install_hotplug.py) + EXTRA_HOTPLUG_UDEV_RULES (DataSourceHetzner.py).
HETZNER = """\
# Installed by cloud-init due to network hotplug userdata
ACTION!="add", GOTO="cloudinit_end"

SUBSYSTEM=="net", ATTR{address}=="86:*", GOTO="cloudinit_hook"
GOTO="cloudinit_end"

LABEL="cloudinit_hook"
SUBSYSTEM=="net", RUN+="/usr/libexec/cloud-init/hook-hotplug"
LABEL="cloudinit_end"
"""
PATCHED = HETZNER.replace('"net", ATTR', '"net", KERNEL!="veth*", ATTR')


class CloudInitHotplugTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rules = self.root / "rules.d"
        self.rules.mkdir()
        self.calls = self.root / "calls"
        self.calls.touch()
        (self.root / "bin").mkdir()
        udevadm = self.root / "bin" / "udevadm"
        udevadm.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == --version ]]; then echo "${UDEV_VERSION:-259}"; exit 0; fi\n'
            'echo "$1" >> "$UDEV_CALLS"\n'
            'if [[ "$1" == verify ]]; then echo "verify says"; exit "${VERIFY_STATUS:-0}"; fi\n'
            'exit "${RELOAD_STATUS:-0}"\n')
        udevadm.chmod(0o755)

    def run_script(self, **env):
        return subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                 "UDEV_RULES_DIR": str(self.rules), "UDEV_CALLS": str(self.calls), **env})

    def write_cloud_init(self, text):
        (self.rules / CLOUD_INIT).write_text(text)

    def udev_calls(self):
        return self.calls.read_text().split()

    def test_installs_for_the_original_and_the_hand_patched_rule(self):
        for text in (HETZNER, PATCHED):
            with self.subTest(text=text):
                (self.rules / OURS).unlink(missing_ok=True)
                self.write_cloud_init(text)
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("veth exception installed", result.stdout)
                self.assertEqual((self.rules / OURS).stat().st_mode & 0o777, 0o644)
                # cloud-init's own file is never edited.
                self.assertEqual((self.rules / CLOUD_INIT).read_text(), text)

    def test_second_run_and_a_file_rewritten_by_cloud_init_change_nothing(self):
        self.write_cloud_init(PATCHED)
        self.run_script()
        self.assertEqual(self.udev_calls(), ["verify", "control"])
        ours = (self.rules / OURS).read_text()
        self.write_cloud_init(HETZNER)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("in place", result.stdout)
        self.assertEqual((self.rules / OURS).read_text(), ours)
        self.assertEqual(self.udev_calls(), ["verify", "control"])

    def test_nothing_without_the_file_or_with_another_rule(self):
        other = (
            None,
            HETZNER.replace("86:*", "86:00:00:*"),  # narrower filter, as in cloud-init PR 6935
            HETZNER.replace('SUBSYSTEM=="net", ATTR', '# SUBSYSTEM=="net", ATTR'),
            HETZNER.replace("hook-hotplug", "something-else"),
        )
        for text in other:
            with self.subTest(text=text):
                if text is not None:
                    self.write_cloud_init(text)
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("nothing", result.stdout)
                self.assertFalse((self.rules / OURS).exists())
        self.assertEqual(self.udev_calls(), [])

    def test_rejected_rule_changes_nothing(self):
        self.write_cloud_init(HETZNER)
        result = self.run_script(VERIFY_STATUS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("verify says", result.stderr)
        self.assertIn("nothing changed", result.stderr)
        self.assertFalse((self.rules / OURS).exists())
        self.assertEqual(self.udev_calls(), ["verify"])

    def test_old_udev_has_no_verify(self):
        self.write_cloud_init(HETZNER)
        self.assertEqual(self.run_script(UDEV_VERSION="249").returncode, 0)
        self.assertEqual(self.udev_calls(), ["control"])

    def test_failed_reload_puts_the_previous_state_back(self):
        self.write_cloud_init(HETZNER)
        result = self.run_script(RELOAD_STATUS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("put back", result.stderr)
        self.assertFalse((self.rules / OURS).exists())
        (self.rules / OURS).write_text("# older version\n")
        self.assertEqual(self.run_script(RELOAD_STATUS="1").returncode, 1)
        self.assertEqual((self.rules / OURS).read_text(), "# older version\n")

    def test_rule_matches_only_veth_and_is_read_after_cloud_init(self):
        self.assertGreater(OURS, CLOUD_INIT)
        text = subprocess.run(["bash", str(SCRIPT), "--print-rule"],
                              capture_output=True, text=True, check=True).stdout
        active = [l for l in text.splitlines() if l and not l.startswith("#")]
        self.assertEqual(len(active), 1)
        self.assertIn('KERNEL=="veth*", ATTR{address}=="86:*"', active[0])
        # RUN="" is invalid for udev, RUN+= would keep the hook.
        self.assertTrue(active[0].endswith(', RUN="/usr/bin/true"'))

    def test_deploy_runs_it(self):
        workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
        self.assertIn("sudo ./scripts/011-setup-cloud-init-hotplug.sh", workflow)


if __name__ == "__main__":
    unittest.main()
