"""Agent requests (infra-vps#8): scripts/agent_executor.py through security-fix-bot.py."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_security_fix_bot import BOT, FakeApi, ROOT  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_executor", ROOT / "scripts" / "agent_executor.py")
agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent)
agent.log = lambda text: None


class RuleGrammarTests(unittest.TestCase):
    def test_exact_rule_matches_only_the_same_argv(self):
        rule = ["systemctl", "restart", "nginx"]
        self.assertTrue(agent.rule_matches(rule, ["systemctl", "restart", "nginx"]))
        for argv in (["systemctl", "restart", "nginx", ";", "rm", "-rf", "/"],  # no prefix match
                     ["systemctl", "restart", "nginx; rm -rf /"],
                     ["systemctl", "restart", "nginx "],
                     ["systemctl", "restart"],
                     ["systemctl", "Restart", "nginx"]):
            self.assertFalse(agent.rule_matches(rule, argv), argv)

    def test_placeholders_are_strict(self):
        name = ["systemctl", "restart", "{name}"]
        self.assertTrue(agent.rule_matches(name, ["systemctl", "restart", "nginx.service"]))
        for bad in ("-rf", "../etc", "a b", "x;y", "x/y", "$(id)", "`id`", "a|b", "x&", ""):
            self.assertFalse(agent.rule_matches(name, ["systemctl", "restart", bad]), bad)
        ip = ["fail2ban-client", "set", "sshd", "banip", "{ip}"]
        for good in ("203.0.113.7", "2001:db8::1"):
            self.assertTrue(agent.rule_matches(ip, ip[:4] + [good]), good)
        for bad in ("203.0.113.7; reboot", "203.0.113.007", "203.0.113.0/24", "2001:DB8::1",
                    "-1", "localhost", "203.0.113.7 "):
            self.assertFalse(agent.rule_matches(ip, ip[:4] + [bad]), bad)
        num = ["journalctl", "-n", "{int}"]
        self.assertTrue(agent.rule_matches(num, ["journalctl", "-n", "50"]))
        for bad in ("-5", "5;", "1e3", "9999999999"):
            self.assertFalse(agent.rule_matches(num, ["journalctl", "-n", bad]), bad)
        pkg = ["apt-get", "install", "-y", "--only-upgrade", "{pkg}"]
        self.assertTrue(agent.rule_matches(pkg, pkg[:4] + ["libssl3t64"]))
        self.assertFalse(agent.rule_matches(pkg, pkg[:4] + ["-oAPT::Update::Pre-Invoke::=x"]))

    def test_bad_rules_are_refused(self):
        for argv in (["systemctl", "restart", "x{name}"],     # partial placeholder
                     ["systemctl", "restart", "{name"],
                     ["systemctl", "{anything}"],              # unknown placeholder
                     ["{name}", "restart"],                    # command must be literal
                     ["/usr/bin/systemctl", "restart", "x"],   # path, not a name
                     ["bash", "-c", "echo"],                   # interpreter
                     ["python3.12", "/x.py"], ["env", "x"], ["sudo", "id"],
                     ["systemctl", "restart", "nginx\n"],
                     ["systemctl", "restart", "ngіnx"],        # Cyrillic i
                     ["systemctl", ""], [], "systemctl restart x"):
            self.assertIsNotNone(agent.validate_rule({"argv": argv}), argv)
        self.assertIsNone(agent.validate_rule({"argv": ["systemctl", "restart", "{name}"]}))

    def test_always_only_for_plain_commands(self):
        self.assertTrue(agent.always_allowed(["systemctl", "restart", "nginx"]))
        self.assertFalse(agent.always_allowed(["bash", "-c", "id"]))
        self.assertFalse(agent.always_allowed(["sh", "x"]))
        self.assertFalse(agent.always_allowed(["docker", "ps", "--format", "{{.Names}}"]))

    def test_clean_text_removes_invisible_and_bidi(self):
        self.assertEqual(agent.clean_text("a‮bc\nd\x00e​", 100), "a bc d e")


class RulesFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = agent.RULES_FILE
        agent.RULES_FILE = Path(self.tmp.name) / "etc" / "agent-allow.json"

    def tearDown(self):
        agent.RULES_FILE = self.old
        self.tmp.cleanup()

    def test_add_and_match(self):
        self.assertIsNone(agent.add_rule(["systemctl", "restart", "nginx"], "100", "r1"))
        self.assertIsNone(agent.add_rule(["systemctl", "restart", "nginx"], "100", "r2"))
        data = json.loads(agent.RULES_FILE.read_text())
        self.assertEqual(len(data["rules"]), 1)
        self.assertEqual(agent.RULES_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(agent.matching_rule(["systemctl", "restart", "nginx"]),
                         ["systemctl", "restart", "nginx"])
        self.assertIsNone(agent.matching_rule(["systemctl", "stop", "nginx"]))

    def test_broken_file_means_no_rules_and_is_not_overwritten(self):
        agent.RULES_FILE.parent.mkdir()
        agent.RULES_FILE.write_text('{"rules": [ broken')
        self.assertIsNone(agent.matching_rule(["systemctl", "restart", "nginx"]))
        self.assertIn("not overwritten", agent.add_rule(["systemctl", "restart", "nginx"], "1", "r"))
        self.assertEqual(agent.RULES_FILE.read_text(), '{"rules": [ broken')

    def test_hand_written_bad_rule_is_ignored(self):
        agent.RULES_FILE.parent.mkdir()
        agent.RULES_FILE.write_text(json.dumps({"rules": [
            {"argv": ["bash", "-c", "{name}"]}, {"argv": ["systemctl", "restart", "{name}"]}]}))
        self.assertIsNone(agent.matching_rule(["bash", "-c", "x"]))
        self.assertIsNotNone(agent.matching_rule(["systemctl", "restart", "x"]))


class AgentRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.api = FakeApi()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        # The executor runs commands with a clean environment, so the fakes
        # have the calls file written in; docker (report fixes) is on PATH only.
        tools = self.root / "tools"
        tools.mkdir()
        for folder, name, body in (
                (self.bin, "systemctl", 'echo "systemctl $*" >> CALLS; echo "active"'),
                (self.bin, "failing", 'echo "failing $*" >> CALLS; echo "boom"; exit 3'),
                (self.bin, "bash", 'echo "bash $*" >> CALLS'),
                (self.bin, "envdump", '/usr/bin/env | /usr/bin/sort >> CALLS; pwd >> CALLS'),
                (tools, "docker", 'printf "%s | %s\\n" "$PWD" "$*" >> CALLS')):
            path = folder / name
            path.write_text(f"#!/bin/sh\n{body.replace('CALLS', str(self.calls))}\n")
            path.chmod(0o755)
        self.inbox = self.root / "requests" / "inbox"
        self.results = self.root / "requests" / "results"
        self.inbox.mkdir(parents=True)
        self.results.mkdir()
        self.rules = self.root / "etc" / "agent-allow.json"
        self.reports = self.root / "reports"
        self.reports.mkdir()
        (self.root / "stack").mkdir()
        self.settings = {"AGENT_REQUESTS": "on"}
        self.env = {
            **os.environ,
            "REPORT_DIR": str(self.reports),
            "NOTIFY_CONFIG_FILE": str(self.root / "notify.env"),
            "TELEGRAM_API_URL": self.api.url,
            "SECURITY_REPORT_BIN": str(self.root / "report.sh"),
            "AGENT_REQUESTS_DIR": str(self.root / "requests"),
            "AGENT_STATE_DIR": str(self.root / "state"),
            "AGENT_RULES_FILE": str(self.rules),
            "AGENT_UID": str(os.getuid()),
            "AGENT_GID": str(os.getgid()),
            "AGENT_EXEC_PATH": str(self.bin),
            "GITHUB_API_URL": self.api.url,
            "CALLS": str(self.calls),
            "PATH": f"{tools}:{os.environ['PATH']}",
        }
        (self.root / "report.sh").write_text('echo "rescan" >> "$CALLS"\n')

    def tearDown(self):
        self.api.close()
        self.tmp.cleanup()

    # -- helpers --
    def bot(self):
        lines = ["TELEGRAM_BOT_TOKEN=T", "TELEGRAM_CHAT_ID=100"]
        lines += [f"{k}={v}" for k, v in self.settings.items()]
        (self.root / "notify.env").write_text("\n".join(lines) + "\n")
        result = subprocess.run(["python3", "-I", str(BOT), "--once"], env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def submit(self, request_id, argv, reason="disk is full", service="nginx", **extra):
        body = {"id": request_id, "argv": argv, "reason": reason, "service": service, **extra}
        tmp = self.inbox / f".{request_id}.tmp"
        tmp.write_text(json.dumps(body))
        tmp.rename(self.inbox / f"{request_id}.json")

    def press(self, data, message, user=100, chat=100, text=None):
        self.api.updates.append({"update_id": len(self.api.requests) + 1, "callback_query": {
            "id": "cb", "data": data, "from": {"id": user},
            "message": {"message_id": message["id"], "chat": {"id": chat},
                        "text": message["text"] if text is None else text}}})
        return self.bot()

    def asked(self):
        """The last request message with buttons: its id, text and button data."""
        for n, call in reversed(list(enumerate(self.api.telegram_calls("sendMessage")))):
            if "reply_markup" in call:
                buttons = json.loads(call["reply_markup"])["inline_keyboard"][0]
                return {"id": 1001 + n, "text": call["text"],
                        "buttons": {b["text"]: b["callback_data"] for b in buttons}}
        return None

    def result(self, request_id):
        return json.loads((self.results / f"{request_id}.json").read_text())

    def ran(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def answers(self):
        return [a["text"] for a in self.api.telegram_calls("answerCallbackQuery")]

    # -- tests --
    def test_off_by_default_nothing_happens(self):
        self.settings = {}
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        self.assertEqual(self.api.telegram_calls("sendMessage"), [])
        self.assertTrue((self.inbox / "r1.json").exists())
        self.assertFalse((self.results / "r1.json").exists())

    def test_once_runs_exactly_once(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.assertIn("systemctl restart nginx", msg["text"])
        self.assertIn("Зачем (со слов агента): disk is full", msg["text"])
        self.assertEqual(list(msg["buttons"]), ["✅ Один раз", "♾ Всегда", "✖ Отклонить"])
        self.assertEqual(self.ran(), "")  # nothing before an answer
        self.assertFalse((self.inbox / "r1.json").exists())
        self.assertEqual(self.result("r1")["status"], "pending")

        self.press(msg["buttons"]["✅ Один раз"], msg)
        self.assertEqual(self.ran(), "systemctl restart nginx\n")
        result = self.result("r1")
        self.assertEqual((result["status"], result["decision"], result["exit_code"]), ("done", "once", 0))
        self.assertIn("active", result["output"])
        self.assertEqual(self.results.joinpath("r1.json").stat().st_mode & 0o777, 0o640)
        self.assertIn("✅ Готово: systemctl restart nginx", self.api.telegram_calls("sendMessage")[-1]["text"])
        self.assertFalse(self.rules.exists())

        self.press(msg["buttons"]["✅ Один раз"], msg)  # replay
        self.press(msg["buttons"]["♾ Всегда"], msg)
        self.assertEqual(self.ran(), "systemctl restart nginx\n")
        self.assertEqual(self.answers()[-2:], ["Заявка уже обработана или устарела"] * 2)
        log = (self.reports / "fixes.log").read_text()
        self.assertIn("agent-request r1 received", log)
        self.assertIn("agent-request r1 approved (once) by user 100", log)

    def test_always_adds_an_exact_rule_and_the_next_one_runs_without_asking(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.press(msg["buttons"]["♾ Всегда"], msg)
        self.assertEqual(json.loads(self.rules.read_text())["rules"][0]["argv"],
                         ["systemctl", "restart", "nginx"])
        self.assertEqual(self.result("r1")["decision"], "always")

        self.submit("r2", ["systemctl", "restart", "nginx"])
        self.bot()
        self.assertEqual(self.ran(), "systemctl restart nginx\n" * 2)
        self.assertEqual(self.result("r2")["decision"], "rule")
        last = self.api.telegram_calls("sendMessage")[-1]
        self.assertNotIn("reply_markup", last)
        self.assertIn("по правилу: systemctl restart nginx — ✅", last["text"])

        self.submit("r3", ["systemctl", "restart", "nginx", "postgres"])  # longer: asks
        self.submit("r4", ["systemctl", "restart", "nginx;reboot"])
        self.bot()
        self.assertEqual(self.ran().count("\n"), 2)
        self.assertEqual(self.result("r3")["status"], "pending")
        self.assertEqual(self.result("r4")["status"], "pending")

    def test_reject(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.press(msg["buttons"]["✖ Отклонить"], msg)
        self.press(msg["buttons"]["✅ Один раз"], msg)
        self.assertEqual(self.ran(), "")
        self.assertEqual((self.result("r1")["status"], self.result("r1")["decision"]),
                         ("rejected", "reject"))
        self.assertTrue(self.api.telegram_calls("editMessageText")[-1]["text"].startswith("✖ Отклонено"))

    def test_timeout_is_a_refusal(self):
        self.settings["AGENT_REQUEST_TTL"] = "0"
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.assertEqual((self.result("r1")["status"], self.result("r1")["decision"]),
                         ("expired", "timeout"))
        self.assertIn("Истекло", self.api.telegram_calls("editMessageText")[-1]["text"])
        self.press(msg["buttons"]["✅ Один раз"], msg)
        self.assertEqual(self.ran(), "")

    def test_only_the_admin_in_the_chat_may_answer(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.press(msg["buttons"]["✅ Один раз"], msg, user=666)
        self.press(msg["buttons"]["✅ Один раз"], msg, chat=666)
        self.assertEqual(self.ran(), "")
        self.assertEqual(self.answers(), ["Нет доступа", "Нет доступа"])
        self.assertEqual(self.result("r1")["status"], "pending")
        self.press(msg["buttons"]["✅ Один раз"], msg)  # still answerable by the admin
        self.assertEqual(self.ran(), "systemctl restart nginx\n")

    def test_button_must_belong_to_the_message_that_showed_the_command(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.press(msg["buttons"]["✅ Один раз"], {**msg, "id": 5})
        self.press(msg["buttons"]["✅ Один раз"], msg, text="🤖 something else")
        self.press("areq:once:" + "0" * 16, msg)
        self.press("areq:run:" + msg["buttons"]["✅ Один раз"].split(":")[2], msg)
        self.assertEqual(self.ran(), "")
        self.assertEqual(self.answers(), ["Кнопка не совпадает с заявкой"] * 2
                         + ["Заявка уже обработана или устарела"] * 2)

    def test_changing_the_request_after_it_was_shown_changes_nothing(self):
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        msg = self.asked()
        self.submit("r1", ["systemctl", "poweroff"])  # same id, other command
        self.press(msg["buttons"]["✅ Один раз"], msg)
        self.assertEqual(self.ran(), "systemctl restart nginx\n")
        self.assertEqual(self.result("r1")["argv"], ["systemctl", "restart", "nginx"])
        self.assertFalse((self.inbox / "r1.json").exists())
        self.assertEqual(len([c for c in self.api.telegram_calls("sendMessage") if "reply_markup" in c]), 1)

    def test_invalid_requests_are_refused_without_running_or_asking(self):
        cases = {
            "shell": ["systemctl restart nginx; rm -rf /"],
            "path": ["/usr/bin/systemctl", "restart", "nginx"],
            "unknown": ["rm", "-rf", "/"],
            "control": ["systemctl", "restart", "nginx\n"],
            "unicode": ["systemctl", "restart", "ngіnx"],
            "bidi": ["systemctl", "restart", "x‮"],
            "empty": [],
            "string": "systemctl restart nginx",
            "inbox": ["bash", "/var/lib/infra-vps/agent-requests/inbox/x.sh"],
        }
        for request_id, argv in cases.items():
            self.submit(request_id, argv)
        self.submit("extra", ["systemctl", "status"], approve=True)
        (self.inbox / "mismatch.json").write_text(json.dumps(
            {"id": "other", "argv": ["systemctl", "status"], "reason": "x"}))
        (self.inbox / "noreason.json").write_text(json.dumps({"id": "noreason", "argv": ["systemctl"]}))
        (self.inbox / "big.json").write_text(json.dumps(
            {"id": "big", "argv": ["systemctl"], "reason": "x" * 9000}))
        (self.inbox / "notjson.json").write_text("{")
        secret = self.root / "secret"
        secret.write_text('{"id": "link", "argv": ["systemctl", "status"], "reason": "x"}')
        (self.inbox / "link.json").symlink_to(secret)
        os.mkfifo(self.inbox / "fifo.json")
        self.bot()
        self.assertEqual(self.ran(), "")
        self.assertEqual(self.api.telegram_calls("sendMessage"), [])
        for request_id in [*cases, "extra", "mismatch", "noreason", "big", "notjson", "link", "fifo"]:
            self.assertEqual(self.result(request_id)["status"], "invalid", request_id)
            self.assertFalse((self.inbox / f"{request_id}.json").exists(), request_id)
        self.assertTrue(secret.exists())
        self.assertIn("printable ASCII", self.result("unicode")["error"])
        self.assertIn("not a regular file", self.result("fifo")["error"])

    def test_files_of_another_uid_are_refused(self):
        self.env["AGENT_UID"] = str(os.getuid() + 1)
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.bot()
        self.assertEqual(self.ran(), "")
        self.assertIn("owner uid", self.result("r1")["error"])

    def test_interpreters_get_no_always_button_and_no_rule(self):
        self.submit("r1", ["bash", "-c", "id"])
        self.bot()
        msg = self.asked()
        self.assertEqual(list(msg["buttons"]), ["✅ Один раз", "✖ Отклонить"])
        nonce = msg["buttons"]["✅ Один раз"].split(":")[2]
        self.press(f"areq:always:{nonce}", msg)  # forged: Telegram would not send it
        self.assertFalse(self.rules.exists())
        self.assertIn("Правило не сохранено", self.api.telegram_calls("editMessageText")[-1]["text"])

    def test_auto_runs_are_rate_limited(self):
        self.rules.parent.mkdir()
        self.rules.write_text(json.dumps({"rules": [{"argv": ["systemctl", "restart", "{name}"]}]}))
        self.settings["AGENT_AUTO_PER_HOUR"] = "1"
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.submit("r2", ["systemctl", "restart", "postgres"])
        self.bot()
        self.assertEqual(self.ran(), "systemctl restart nginx\n")
        self.assertEqual(self.result("r2")["status"], "pending")
        self.assertIn("лимит автодействий", self.asked()["text"])

    def test_pending_requests_are_capped_and_ids_are_not_reused(self):
        self.settings["AGENT_MAX_PENDING"] = "1"
        self.submit("r1", ["systemctl", "restart", "nginx"])
        self.submit("r2", ["systemctl", "restart", "postgres"])
        self.bot()
        self.assertEqual(self.result("r2")["decision"], "too-many-pending")
        self.submit("r2", ["systemctl", "status"])  # a used id: dropped, result kept
        self.bot()
        self.assertEqual(self.result("r2")["decision"], "too-many-pending")
        self.assertIn("duplicate id", (self.reports / "fixes.log").read_text())

    def test_failed_command_reports_its_exit_code(self):
        self.submit("r1", ["failing", "now"])
        self.bot()
        msg = self.asked()
        self.press(msg["buttons"]["✅ Один раз"], msg)
        result = self.result("r1")
        self.assertEqual((result["status"], result["exit_code"]), ("failed", 3))
        self.assertIn("boom", self.api.telegram_calls("sendMessage")[-1]["text"])

    def test_commands_get_a_clean_environment_and_no_shell(self):
        self.submit("r1", ["envdump", "$(id)"])
        self.bot()
        msg = self.asked()
        self.assertIn("envdump '$(id)'", msg["text"])  # shown quoted, exactly as it runs
        self.press(msg["buttons"]["✅ Один раз"], msg)
        ran = self.ran()
        self.assertNotIn("NOTIFY_CONFIG_FILE", ran)
        self.assertNotIn("TELEGRAM", ran)
        self.assertIn(f"PATH={self.bin}\n", ran)
        self.assertTrue(ran.endswith("\n/\n"))

    def test_stray_files_are_ignored(self):
        (self.inbox / ".r1.tmp").write_text("half")
        (self.inbox / "notes.txt").write_text("x")
        self.bot()
        self.assertTrue((self.inbox / ".r1.tmp").exists())
        self.assertEqual(list(self.results.iterdir()), [])

    def test_report_buttons_still_work_with_agent_requests_on(self):
        (self.reports / "fixes.json").write_text(json.dumps({"expires": "2999-01-01T00:00:00", "proposals": {
            "abcd1234": {"id": "abcd1234", "label": "bot/app", "fixes": 1, "total": 1,
                         "restarts": ["bot-app-1"], "blocked": "", "status": "pending",
                         "action": {"type": "compose-pull", "working_dir": str(self.root / "stack")}}}}))
        self.press("fix:abcd1234", {"id": 7, "text": "report"})
        self.assertIn("run:abcd1234", self.api.telegram_calls("sendMessage")[-1]["reply_markup"])
        self.press("run:abcd1234", {"id": 7, "text": "confirm"})
        self.assertIn("compose pull", self.ran())
        self.assertIn("rescan", self.ran())

    # -- GitHub requests (infra-vps#15) --
    def github(self, request_id, spec, reason="CI failed"):
        body = {"id": request_id, "github": spec, "reason": reason}
        (self.inbox / f"{request_id}.json").write_text(json.dumps(body))

    def test_github_reads_run_without_asking_and_only_for_allowed_repos(self):
        import base64
        self.settings = {"AGENT_REQUESTS": "on", "GITHUB_FIX_TOKEN": "GH", "AGENT_FEED_REPOS": "o/a"}
        self.api.github_routes = {
            "/repos/o/a/contents/tests/x.py?ref=main": (200, {
                "type": "file", "encoding": "base64",
                "content": base64.b64encode(b"one\ntwo\nthree\n").decode()}),
            "/repos/o/a/compare/abc...def": (200, "diff --git a/x b/x\n+new\n"),
            "/repos/o/a/actions/runs/55": (200, {"name": "CI", "run_number": 9, "conclusion": "failure"}),
            "/repos/o/a/actions/runs/55/jobs?filter=latest&per_page=50": (200, {"jobs": [
                {"id": 66, "name": "test", "conclusion": "failure",
                 "steps": [{"name": "Run tests", "conclusion": "failure"}]}]}),
            "/repos/o/a/actions/jobs/66/logs": (200, "2026-12-18T10:00:00Z FAIL: t\n2026-12-18T10:00:01Z ##[error]exit 1\n"),
        }
        self.github("f", {"op": "file", "repo": "o/a", "path": "tests/x.py", "first": 2, "last": 3})
        self.github("d", {"op": "diff", "repo": "o/a", "base": "abc", "head": "def"})
        self.github("l", {"op": "log", "repo": "o/a", "run": 55})
        self.github("other", {"op": "file", "repo": "o/secret", "path": "x"})
        self.github("trav", {"op": "file", "repo": "o/a", "path": "../../etc/passwd"})
        self.github("extra", {"op": "diff", "repo": "o/a", "base": "a", "head": "b", "url": "http://x"})
        self.bot()
        self.assertEqual(self.api.telegram_calls("sendMessage"), [])  # reads are silent
        self.assertEqual(self.ran(), "")
        self.assertEqual(self.result("f")["status"], "done")
        self.assertIn("    2 two\n    3 three", self.result("f")["output"])
        self.assertNotIn("one", self.result("f")["output"].split("\n", 1)[1])
        self.assertIn("+new", self.result("d")["output"])
        self.assertIn("failed at step: Run tests", self.result("l")["output"])
        self.assertIn("FAIL: t", self.result("l")["output"])
        self.assertEqual(self.result("other")["status"], "invalid")
        self.assertEqual(self.result("trav")["status"], "invalid")
        self.assertEqual(self.result("extra")["status"], "invalid")
        github_calls = [r for r in self.api.requests if r[1].startswith("/repos/")]
        self.assertTrue(github_calls and all(r[0] == "GET" for r in github_calls))
        self.assertTrue(all(r[3].get("Authorization") == "Bearer GH" for r in github_calls))
        self.assertNotIn("/repos/o/secret", " ".join(r[1] for r in github_calls))
        self.assertIn('agent-request d github {"op": "diff"', (self.reports / "fixes.log").read_text())

    def test_github_issue_only_in_the_private_repo_and_rate_limited(self):
        self.settings = {"AGENT_REQUESTS": "on", "GITHUB_FIX_TOKEN": "GH",
                         "AGENT_GITHUB_ISSUE_REPOS": "o/private", "AGENT_GITHUB_ISSUES_PER_DAY": "1"}
        self.github("i1", {"op": "issue", "repo": "o/private", "title": "CI: test fails\u202e",
                           "body": "## Причина\nдата в тесте"})
        self.github("i2", {"op": "issue", "repo": "IavnFGV/infra-vps", "title": "x", "body": "y"})
        self.bot()
        self.github("i3", {"op": "issue", "repo": "o/private", "title": "again", "body": "y"})
        self.bot()
        self.assertEqual(self.result("i1")["status"], "done")
        self.assertEqual(self.result("i1")["output"], "https://github.com/o/private/issues/7")
        self.assertEqual(self.result("i2")["status"], "invalid")      # public repo: no issue
        self.assertEqual(self.result("i3")["decision"], "rate-limit")
        posts = [r for r in self.api.requests if r[0] == "POST" and r[1].startswith("/repos/")]
        self.assertEqual(len(posts), 1)
        body = json.loads(posts[0][2])
        self.assertEqual(body["title"], "[ops-agent] CI: test fails")
        self.assertIn("дата в тесте", body["body"])
        self.assertIn("Создано ops-agent", body["body"])
        sent = self.api.telegram_calls("sendMessage")
        self.assertEqual(len(sent), 1)
        self.assertIn("Агент завёл issue: https://github.com/o/private/issues/7", sent[0]["text"])

    def test_github_off_and_reads_rate_limited(self):
        self.settings = {"AGENT_REQUESTS": "on", "GITHUB_FIX_TOKEN": "GH", "AGENT_FEED_REPOS": "o/a",
                         "AGENT_GITHUB_PER_HOUR": "1"}
        self.api.github_routes = {"/repos/o/a/compare/a...b": (200, "d")}
        self.github("g1", {"op": "diff", "repo": "o/a", "base": "a", "head": "b"})
        self.github("g2", {"op": "diff", "repo": "o/a", "base": "a", "head": "b"})
        self.bot()
        self.assertEqual(self.result("g1")["status"], "done")
        self.assertEqual(self.result("g2")["decision"], "rate-limit")
        self.settings["AGENT_GITHUB"] = "off"
        self.github("g3", {"op": "diff", "repo": "o/a", "base": "a", "head": "b"})
        self.bot()
        self.assertEqual(self.result("g3")["decision"], "github-off")

    def test_agent_check_cli(self):
        path = self.root / "r1.json"
        path.write_text(json.dumps({"id": "r1", "argv": ["systemctl", "restart", "nginx"], "reason": "x"}))
        out = subprocess.run(["python3", "-I", str(BOT), "agent-check", str(path)], env=self.env,
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("would ask in Telegram: once / always / reject", out.stdout)
        self.assertEqual(self.ran(), "")


if __name__ == "__main__":
    unittest.main()
