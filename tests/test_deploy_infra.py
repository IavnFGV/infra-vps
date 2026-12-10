import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DeployInfraTests(unittest.TestCase):
    def run_deploy(self, nginx_test_status=0, egress_denied_connect="403", docker_ro_create="403"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "config").mkdir()
            (root / "bin").mkdir()
            # Fixed profiles, so the test does not follow the real config/egress.yml.
            (root / "config" / "egress.yml").write_text(
                "englishbot:\n  - chatgpt.com\nops-agent:\n  - openrouter.ai\n")
            stack_dir = root / "hello-test"
            stack_dir.mkdir()
            for name in (
                "006-deploy-infra.sh",
                "init-edge-network.sh",
                "init-egress-network.sh",
                "check-egress.sh",
                "check-docker-ro.sh",
                "egress-profiles.py",
                "prune-egress-profiles.sh",
                "check-nginx.sh",
            ):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            docker = root / "bin" / "docker"
            docker.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s @%s\\n" "$*" "$PWD" >> "$DOCKER_CALLS"\n'
                'if [[ "$1 $2" == "ps -a" ]]; then exit 0; fi\n'
                'if [[ "$1" == ps ]]; then printf "c1\\nc2\\nc3\\n"; exit 0; fi\n'
                'if [[ "$1 $2" == "network inspect" ]]; then\n'
                '  [[ "$*" == *Internal* ]] && echo true\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$1" == run ]]; then\n'
                '  net=""; prev=""; method=GET\n'
                '  for arg in "$@"; do [[ "$prev" == --network ]] && net="$arg"; [[ "$prev" == -X ]] && method="$arg"; prev="$arg"; done\n'
                '  if [[ "${@: -1}" == http://docker-ro:2375* ]]; then\n'
                '    [[ "$net" == egress-ops-agent ]] || exit 6\n'
                '    path="${@: -1}"; path="${path#http://docker-ro:2375}"\n'
                '    if [[ "$*" != *-w* ]]; then printf "{\\"Env\\":[\\"PATH=<redacted by docker-ro>\\"]}"; exit 0; fi\n'
                '    if [[ "$method $path" == "POST /containers/create" ]]; then printf "$DOCKER_RO_CREATE"; exit 0; fi\n'
                '    if [[ "$*" == *" -d "* || "$*" == *Upgrade* || "$path" == *..* || "$path" == *%* || "$path" == *//* ]]; then printf 403; exit 0; fi\n'
                '    case "$method $path" in\n'
                '      "HEAD /_ping"|"GET /_ping"|"GET /v1.41/version"|"GET /containers/json?all=1"|"GET /containers/"*/json|"GET /containers/"*/logs*|"GET /events"*|"GET /images/json") printf 200 ;;\n'
                '      *) printf 403 ;;\n'
                '    esac\n'
                '    exit 0\n'
                '  fi\n'
                '  case "$net ${@: -1}" in\n'
                '    "egress-englishbot https://chatgpt.com/"|"egress-ops-agent https://openrouter.ai/") printf 200 ;;\n'
                '    "egress-englishbot https://openrouter.ai/"|"egress-ops-agent https://chatgpt.com/") printf 403; exit 56 ;;\n'
                '    *https://example.com/) printf "$EGRESS_DENIED_CONNECT"; exit 56 ;;\n'
                '    *1.1.1.1/) exit 7 ;;\n'
                '    *http://example.com/) exit 6 ;;\n'
                '  esac\n'
                '  exit 99\n'
                'fi\n'
                'if [[ "$1" == inspect ]]; then\n'
                '  printf "infra-vps-nginx:local\\tinfra-vps\\t/infra\\n"\n'
                '  printf "infra-vps-nginx:local\\thello-test\\t%s\\n" "$STACK_DIR"\n'
                '  printf "englishbot-app\\tenglishbot\\t/elsewhere\\n"\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$*" == "compose run "* ]]; then\n'
                '  cat >/dev/null\n'
                '  exit "$NGINX_TEST_STATUS"\n'
                'fi\n'
            )
            docker.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                "DOCKER_CALLS": str(root / "docker-calls"),
                "STACK_DIR": str(stack_dir),
                "NGINX_TEST_STATUS": str(nginx_test_status),
                "EGRESS_DENIED_CONNECT": egress_denied_connect,
                "DOCKER_RO_CREATE": docker_ro_create,
                "DOCKER_GID": "983",
                "CERTBOT_UID": "1000",
                "CERTBOT_GID": "1000",
            }
            result = subprocess.run(
                ["bash", "-se"],
                input='./scripts/006-deploy-infra.sh\nprintf "CI_DONE\\n"\n',
                text=True,
                capture_output=True,
                cwd=root,
                env=env,
            )
            self.env_file = (root / ".env").read_text()
            self.egress_compose = ((root / "docker-compose.egress.yml").read_text()
                                   if (root / "docker-compose.egress.yml").exists() else None)
            return result, (root / "docker-calls").read_text()

    def test_deploy_preserves_remaining_ci_commands(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CI_DONE", result.stdout)
        self.assertIn("compose pull certbot", calls)
        self.assertRegex(calls, r"compose build --pull --build-arg SECURITY_REFRESH=\d{8}T\d{6} nginx")
        self.assertLess(calls.index("compose build"), calls.index("compose run"))
        self.assertIn("--interactive=false", calls)
        self.assertLess(calls.index("compose run"), calls.index("compose up"))

    def test_deploys_egress_proxy_and_checks_isolation(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("network inspect --format {{.Internal}} egress-englishbot @", calls)
        self.assertIn("network inspect --format {{.Internal}} egress-ops-agent @", calls)
        self.assertRegex(calls, r"compose build --pull --build-arg SECURITY_REFRESH=\d{8}T\d{6} nginx egress-proxy-englishbot docker-ro @")
        self.assertIn("compose up -d --wait egress-proxy-englishbot egress-proxy-ops-agent @", calls)
        self.assertLess(calls.index("ps -a --filter label=infra-vps.egress-profile"),
                        calls.index("compose up -d --wait egress-proxy"))
        self.assertLess(calls.index("compose up -d --wait egress-proxy"), calls.index("run --rm --network egress-englishbot"))
        self.assertIn("run --rm --network egress-ops-agent", calls)
        self.assertIn("Egress isolation OK.", result.stdout)
        self.assertIn("COMPOSE_FILE=docker-compose.yml:docker-compose.egress.yml", self.env_file)
        self.assertIn("  egress-proxy-ops-agent:", self.egress_compose)
        self.assertLess(calls.index("network inspect --format {{.Internal}} egress-ops-agent"),
                        calls.index("compose config"))

    def test_broken_egress_isolation_fails_deploy(self):
        result, calls = self.run_deploy(egress_denied_connect="200")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL [englishbot on egress-englishbot] https://example.com/", result.stdout)
        self.assertNotIn("CI_DONE", result.stdout)

    def test_deploys_docker_ro_and_checks_it(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(calls, r"compose build --pull --build-arg SECURITY_REFRESH=\d{8}T\d{6} nginx egress-proxy-englishbot docker-ro @")
        self.assertIn("DOCKER_GID=983", self.env_file)
        self.assertLess(calls.index("compose up -d --wait egress-proxy"), calls.index("compose up -d --wait docker-ro"))
        self.assertIn("OK   POST /containers/create -> 403", result.stdout)
        self.assertIn("OK   docker-ro does not resolve on edge", result.stdout)
        self.assertIn("Read-only Docker API proxy OK.", result.stdout)
        self.assertIn("CI_DONE", result.stdout)

    def test_docker_ro_write_fails_deploy(self):
        result, calls = self.run_deploy(docker_ro_create="201")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL POST /containers/create -> 201", result.stdout)
        self.assertNotIn("CI_DONE", result.stdout)

    def test_recreates_other_stacks_using_the_nginx_image(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        recreated = [line for line in calls.splitlines() if line.startswith("compose up -d --wait @")]
        self.assertEqual(len(recreated), 1, calls)
        self.assertTrue(recreated[0].endswith("/hello-test"), recreated)
        self.assertLess(calls.index("compose up -d nginx"), calls.index("compose up -d --wait @"))

    def test_invalid_nginx_config_prevents_recreation(self):
        result, calls = self.run_deploy(nginx_test_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("compose up", calls)
        self.assertNotIn("CI_DONE", result.stdout)


class InstallDockgeTests(unittest.TestCase):
    def run_install(self, **extra_env):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            docker = root / "bin" / "docker"
            docker.write_text('#!/usr/bin/env bash\nprintf "%s @%s\\n" "$*" "$PWD" >> "$DOCKER_CALLS"\n')
            docker.chmod(0o755)
            chown = root / "bin" / "chown"
            chown.write_text("#!/usr/bin/env bash\nexit 0\n")
            chown.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                "DOCKER_CALLS": str(root / "docker-calls"),
                "ALLOW_NON_ROOT": "true",
                "DOCKGE_DIR": str(root / "dockge"),
                "DOCKGE_STACKS_DIR": str(root / "dockge" / "stacks"),
                "DOCKGE_USER": os.environ.get("USER") or "root",
                **extra_env,
            }
            result = subprocess.run(["bash", str(ROOT / "scripts" / "007-install-dockge.sh")],
                                    text=True, capture_output=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            return ((root / "docker-calls").read_text(),
                    (root / "dockge" / "compose.yaml").read_text())

    def test_builds_patched_image_and_runs_it(self):
        calls, compose = self.run_install()
        self.assertRegex(calls, r"build --pull --build-arg SECURITY_REFRESH=\d{8}T\d{6} "
                                r"-t infra-vps-dockge:local \S+/dockge/image")
        self.assertLess(calls.index("build"), calls.index("compose up -d"))
        self.assertIn("image: infra-vps-dockge:local", compose)
        self.assertIn("pull_policy: never", compose)
        self.assertIn("infra-vps.fix: github-workflow", compose)
        self.assertIn("127.0.0.1:5001:5001", compose)
        self.assertTrue((ROOT / "dockge" / "image" / "Dockerfile").is_file())

    def test_explicit_upstream_image_is_not_built(self):
        calls, compose = self.run_install(DOCKGE_IMAGE="louislam/dockge:1")
        self.assertNotIn("build", calls)
        self.assertIn("image: louislam/dockge:1", compose)
        self.assertIn("pull_policy: missing", compose)


if __name__ == "__main__":
    unittest.main()
