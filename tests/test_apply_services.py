from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CARD = "SERVICE_NAME=chat\nDOMAIN=chat.example\nUPSTREAM_HOST=chat-app\nUPSTREAM_PORT=8080\nSTATIC_SECRET=s\n"


class ApplyServicesTests(unittest.TestCase):
    def apply(self, extra=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("scripts", "bin", "registry/services", "cards", "certbot/conf/live/chat.example"):
                (root / name).mkdir(parents=True)
            shutil.copy2(ROOT / "scripts/apply-services.sh", root / "scripts")
            (root / "bin/docker").write_text("#!/bin/sh\nexit 0\n")
            (root / "bin/docker").chmod(0o755)
            (root / "certbot/conf/live/chat.example/fullchain.pem").write_text("x")
            (root / "cards/chat.env").write_text(CARD + "ENABLE_HTTPS=true\nLETSENCRYPT_EMAIL=a@b.c\n" + extra)
            env = dict(os.environ, PATH=f"{root}/bin:{os.environ['PATH']}", HOST_SERVICES_DIR=str(root / "cards"))
            result = subprocess.run(["bash", str(root / "scripts/apply-services.sh")],
                                    env=env, capture_output=True, text=True)
            conf = root / "nginx/sites/chat.conf"
            return result, conf.read_text() if conf.exists() else ""

    def test_defaults_add_nothing(self):
        result, conf = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("client_max_body_size", conf)
        self.assertNotIn("add_header", conf)

    def test_upload_limit_and_framing(self):
        result, conf = self.apply("CLIENT_MAX_BODY_SIZE=1024m\nX_FRAME_OPTIONS=SAMEORIGIN\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("client_max_body_size 1024m;", conf)
        self.assertIn("add_header X-Frame-Options SAMEORIGIN always;", conf)
        self.assertIn("add_header X-Content-Type-Options nosniff always;", conf)

    def test_bad_values_are_refused(self):
        for extra in ('CLIENT_MAX_BODY_SIZE="1m; return 200"\n', "X_FRAME_OPTIONS=ALLOWALL\n"):
            self.assertNotEqual(self.apply(extra)[0].returncode, 0)


if __name__ == "__main__":
    unittest.main()
