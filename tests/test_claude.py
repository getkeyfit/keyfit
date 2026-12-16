import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from keyfit import mcp, shim
from keyfit.adapters import gemini
from keyfit.adapters.claude import ClaudeAdapter, login_command, own_folder, seed, supervisor
from keyfit.adapters.google_mcp import GoogleMcpAdapter
from keyfit.cli import main
from keyfit.realbin import find_real
from keyfit.registry import Project, Registry
from keyfit.shim import Refused, adjust_args

os.environ["KEYFIT_CONFIG_DIR"] = tempfile.mkdtemp()  # tests never touch the real ~/.config/keyfit

FAKE_CLAUDE = f"#!{sys.executable}" + """
import json, os, sys
assert sys.argv[1:] == ["auth", "status", "--json"], sys.argv
folder = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
if os.environ.get("ANTHROPIC_API_KEY"):
    print(json.dumps({"loggedIn": True, "authMethod": "api_key", "configDirectory": folder})); sys.exit(0)
logins = json.loads(os.environ.get("FAKE_CLAUDE", "{}"))
login = logins.get(os.path.realpath(folder))
if not login:
    print(json.dumps({"loggedIn": False, "authMethod": "none", "configDirectory": folder})); sys.exit(1)
print(json.dumps({"loggedIn": True, "configDirectory": folder, **login}))  # a login may name another folder
"""

WORK = {"authMethod": "claude.ai", "email": "me@work.io", "orgId": "org-work", "orgName": "Work", "subscriptionType": "team"}


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text("{}")
        (self.home / ".claude" / "skills").mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "claude"
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.other = self.tmp / "accounts" / "client"
        self.other.mkdir(parents=True)
        self.claude = ClaudeAdapter(timeout=10)
        self.work = {"name": "work", "config_dir": str(self.home / ".claude"), "email": "me@work.io",
                     "org_id": "org-work", "org_name": "Work"}

    def env(self, logins=None, **extra):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", **extra}
        env["FAKE_CLAUDE"] = json.dumps(logins or {})
        return env

    def run_verify(self, conn, logins, **extra):
        env = self.env(logins, **extra)
        self.claude.inject(conn, env)
        return env, self.claude.verify(conn, env)

    def test_default_login_leaves_config_dir_unset(self):
        env = self.env(CLAUDE_CONFIG_DIR="/somewhere/else", ANTHROPIC_API_KEY="sk-x", CLAUDE_CODE_OAUTH_TOKEN="t",
                       ANTHROPIC_BASE_URL="https://proxy", CLAUDE_CODE_USE_BEDROCK="1")
        self.claude.inject(self.work, env)
        for var in ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                    "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK"):
            self.assertNotIn(var, env)

    def test_inject_removes_what_the_docs_say(self):
        # docs/accounts.md: "API keys, OAuth tokens, gateway URLs and cloud-provider switches are removed."
        documented = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                      "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_BASE_URL",
                      "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                      "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_MANTLE",
                      "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CONFIG_DIR")
        env = self.env(ANTHROPIC_MODEL="claude-opus-5-5", **{var: "inherited" for var in documented})
        self.claude.inject(self.work, env)
        self.assertEqual([var for var in documented if var in env], [])
        self.assertEqual(env["ANTHROPIC_MODEL"], "claude-opus-5-5")  # everything else stays as it was

    def test_other_account_sets_config_dir(self):
        env = self.env()
        self.claude.inject(dict(self.work, config_dir=str(self.other)), env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.other))

    def test_confirmed_login(self):
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): WORK})
        self.assertEqual(check.status, "ok", check.detail)
        self.assertIn("Work (team) confirmed", check.detail)

    def test_inherited_api_key_cannot_change_billing(self):
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): WORK}, ANTHROPIC_API_KEY="sk-ant-x")
        self.assertEqual(check.status, "ok")  # scrubbed before Claude ever saw it

    def test_api_key_login_is_rejected(self):
        login = dict(WORK, authMethod="api_key")
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): login})
        self.assertTrue(check.failed)
        self.assertIn("billing", check.detail)

    def test_not_signed_in_gives_login_command(self):
        conn = dict(self.work, config_dir=str(self.other))
        _, check = self.run_verify(conn, {})
        self.assertTrue(check.failed)
        self.assertEqual(check.fix, f"CLAUDE_CONFIG_DIR={self.other} claude auth login")

    def test_claude_reporting_another_config_directory_fails(self):
        login = dict(WORK, configDirectory=str(self.other))  # e.g. a wrapper that moved Claude to another login
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): login})
        self.assertTrue(check.failed)
        self.assertEqual(check.detail, f"Claude used config directory {self.other}")

    def test_fingerprint_follows_the_org_the_folder_is_signed_in_to(self):
        # a cached success never vouches for a folder signed in to another org since
        for conn, state in ((self.work, self.home / ".claude.json"),
                            (dict(self.work, config_dir=str(self.other)), self.other / ".claude.json")):
            state.write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-work"}}))
            before = self.claude.fingerprint(conn, self.env())
            state.write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-other"}}))
            self.assertNotEqual(self.claude.fingerprint(conn, self.env()), before, state)

    def test_wrong_org_fails(self):
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): dict(WORK, orgId="org-other", orgName="Other")})
        self.assertTrue(check.failed)
        self.assertIn("'Other'", check.detail)

    def test_any_login_of_the_org_passes(self):  # account switchers such as claude-swap move between them
        _, check = self.run_verify(self.work, {str(self.home / ".claude"): dict(WORK, email="you@work.io")})
        self.assertEqual(check.status, "ok", check.detail)

    def test_claude_code_that_does_not_name_its_config_directory(self):
        older = FAKE_CLAUDE.replace('"loggedIn": True, "configDirectory": folder, **login', '"loggedIn": True, **login')
        self.assertNotEqual(older, FAKE_CLAUDE)  # the fake's answer really lost its configDirectory
        (self.bin / "claude").write_text(older)
        conn = dict(self.work, config_dir=str(self.other))  # before 2.1.268: no configDirectory in auth status
        _, check = self.run_verify(conn, {str(self.other): WORK})
        self.assertEqual((check.status, check.detail), ("ok", "Work (team) confirmed"))
        _, check = self.run_verify(conn, {str(self.other): dict(WORK, orgId="org-other", orgName="Other")})
        self.assertEqual(check.detail, "signed in to org 'Other', project expects 'Work'")

    def test_a_personal_account_takes_any_claude_login(self):
        personal = {"name": "personal", "config_dir": str(self.home / ".claude"), "email": "me@home.io",
                    "pin_email": True}  # a pin recorded before pinning was dropped no longer counts
        login = {k: v for k, v in WORK.items() if k not in ("orgId", "orgName")}
        _, check = self.run_verify(personal, {str(self.home / ".claude"): dict(login, email="you@home.io")})
        self.assertEqual(check.status, "ok", check.detail)

    def test_login_command_for_default(self):
        self.assertEqual(login_command(self.home / ".claude", {"HOME": str(self.home)}), "claude auth login")

    def test_seed_links_shared_settings_and_trusts_repo(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        (self.home / ".claude.json").write_text(json.dumps({"projects": {str(repo): {"hasTrustDialogAccepted": True}}}))
        made = seed(self.other, {"HOME": str(self.home)}, [repo])
        self.assertTrue((self.other / "settings.json").is_symlink())
        self.assertTrue((self.other / "skills").is_symlink())
        self.assertFalse((self.other / ".credentials.json").exists())
        state = json.loads((self.other / ".claude.json").read_text())
        self.assertTrue(state["projects"][str(repo)]["hasTrustDialogAccepted"])
        self.assertIn("settings.json", made)

    def test_seed_trusts_only_what_the_default_account_trusts(self):
        # trust lets a repository's own hooks and settings run: a new login never trusts more than the old one
        parent, child, stranger = self.tmp / "work", self.tmp / "work" / "client", self.tmp / "stranger"
        for folder in (child, stranger):
            folder.mkdir(parents=True)
        (self.home / ".claude.json").write_text(json.dumps({"projects": {
            str(parent): {"hasTrustDialogAccepted": True}, str(stranger): {"hasTrustDialogAccepted": False}}}))
        seed(self.other, {"HOME": str(self.home)}, [child, stranger])
        state = json.loads((self.other / ".claude.json").read_text())
        self.assertEqual(list(state["projects"]), [str(child)])

    def test_seed_links_the_plugins_settings_enable(self):
        # Claude keeps installed plugins and marketplaces in the config folder; settings.json only enables them
        (self.home / ".claude" / "plugins").mkdir()
        self.assertIn("plugins", seed(self.other, {"HOME": str(self.home)}, []))
        self.assertEqual((self.other / "plugins").resolve(), self.home / ".claude" / "plugins")

    def test_own_folder_is_neither_the_default_nor_shared(self):
        env = {"HOME": str(self.home)}
        accounts = {"claude": {"work": self.work, "client": {"config_dir": str(self.other)}}}
        reg = Registry(self.tmp / "registry.toml", {"projects": {"acme": {"roots": ["/a"], "claude": "client"},
                                                                  "globex": {"roots": ["/g"], "claude": "work"}},
                                                     "accounts": accounts})
        self.assertEqual(own_folder(reg.get("acme"), reg, env), self.other)
        self.assertIsNone(own_folder(reg.get("globex"), reg, env))  # ~/.claude
        self.assertIsNone(own_folder(reg.get("acme"), reg, dict(env, CLAUDE_CONFIG_DIR=str(self.other))))  # your shell's
        reg.data["projects"]["initech"] = {"roots": ["/i"], "claude": "client"}
        self.assertIsNone(own_folder(reg.get("acme"), reg, env))  # another project's account is in it too

    def test_supervisor_reads_only_a_running_one(self):
        self.assertIsNone(supervisor(self.other))  # no daemon.lock
        for lock in ("not json", '{"pid": "x"}', '{"pid": 0}', '{"pid": 99999999}', "[1]"):
            with self.subTest(lock=lock):
                (self.other / "daemon.lock").write_text(lock)
                self.assertIsNone(supervisor(self.other))
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env={"KEYFIT_PROJECT": "acme", "OTHER": "a KEYFIT_PROJECT=globex"})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        (self.other / "daemon.lock").write_text(json.dumps({"pid": proc.pid}))
        self.assertEqual(supervisor(self.other), "")  # two names: not one Keyfit can tell
        (self.other / "daemon.lock").write_text(json.dumps({"pid": proc.pid, "procStart": "Thu Jan  1 00:00:00 2026"}))
        self.assertIsNone(supervisor(self.other))  # another process got the pid

    def test_seed_creates_an_owner_only_folder(self):
        # Claude keeps the account's transcripts and history in this folder
        fresh = self.tmp / "accounts" / "fresh"
        seed(fresh, {"HOME": str(self.home)}, [])
        self.assertEqual((fresh.stat().st_mode & 0o777, (fresh / ".claude.json").stat().st_mode & 0o777),
                         (0o700, 0o600))

    def test_registry_expands_account_reference(self):
        reg = Registry(self.tmp / "r.toml")
        reg.add_project("demo", self.tmp)
        reg.set_account("claude", "work", {"config_dir": "~/.claude", "org_name": "Work"})
        reg.set_connection("demo", "claude", "work")
        reg.save()
        conn = Registry.load(reg.path).get("demo").connections["claude"]
        self.assertEqual(conn, {"config_dir": "~/.claude", "org_name": "Work", "name": "work"})

    def test_checks_skip_superset_wrapper(self):
        wrapper = self.home / ".superset" / "bin"
        wrapper.mkdir(parents=True)
        (wrapper / "claude").write_text("#!/bin/sh\n")
        (wrapper / "claude").chmod(0o755)
        env = {"HOME": str(self.home), "PATH": f"{wrapper}{os.pathsep}{self.bin}"}
        self.assertEqual(find_real("claude", env, skip_wrappers=True), str(self.bin / "claude"))
        self.assertEqual(find_real("claude", env), str(wrapper / "claude"))

    def test_checks_skip_paradev_wrapper(self):
        # Paradev, as Superset is now called, keeps its wrappers in ~/.paradev/bin
        wrapper = self.home / ".paradev" / "bin"
        wrapper.mkdir(parents=True)
        (wrapper / "claude").write_text("#!/bin/sh\n")
        (wrapper / "claude").chmod(0o755)
        env = {"HOME": str(self.home), "PATH": f"{wrapper}{os.pathsep}{self.bin}"}
        self.assertEqual(find_real("claude", env, skip_wrappers=True), str(self.bin / "claude"))
        self.assertEqual(find_real("claude", env), str(wrapper / "claude"))


class AddClaudeTests(unittest.TestCase):
    """`keyfit add claude` from two projects, with a fake claude that has a personal login in ~/.claude and another
    one in a second folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.other = self.tmp / "accounts" / "globex"
        self.other.mkdir(parents=True)
        self.config = self.tmp / "keyfit"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(FAKE_CLAUDE)
        (bin_dir / "claude").chmod(0o755)
        logins = {str(self.home / ".claude"): {"authMethod": "claude.ai", "email": "me@home.io", "subscriptionType": "pro"},
                  str(self.other): {"authMethod": "claude.ai", "email": "me@globex.io", "subscriptionType": "max"}}
        for patcher in (mock.patch.dict(os.environ, {"HOME": str(self.home), "KEYFIT_CONFIG_DIR": str(self.config),
                                                     "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
                                                     "FAKE_CLAUDE": json.dumps(logins)}, clear=True),
                        mock.patch.object(Path, "home", return_value=self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("acme", "globex"):
            (self.tmp / name).mkdir()
            self.run_main("init", "--yes", "--root", str(self.tmp / name), "--name", name)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def registry(self):
        return tomllib.loads((self.config / "registry.toml").read_text())

    def test_two_personal_logins_keep_their_own_accounts(self):
        self.assertEqual(self.run_main("add", "claude", "--project", "acme"),
                         (0, "acme: claude account 'personal' → personal (pro) in ~/.claude\n", ""))
        self.assertEqual(self.run_main("add", "claude", "--project", "globex", "--config-dir", str(self.other)),
                         (0, f"globex: claude account 'personal-2' → personal (max) in {self.other}\n", ""))
        reg = self.registry()
        self.assertEqual(reg["accounts"]["claude"]["personal"],
                         {"config_dir": "~/.claude", "email": "me@home.io"})
        self.assertEqual(reg["accounts"]["claude"]["personal-2"]["config_dir"], str(self.other))
        self.assertEqual((reg["projects"]["acme"]["claude"], reg["projects"]["globex"]["claude"]),
                         ("personal", "personal-2"))

    def test_new_with_a_shared_name_names_who_changed(self):
        self.run_main("add", "claude", "--project", "acme", "--name", "work")
        code, out, err = self.run_main("add", "claude", "--project", "globex", "--new", "--name", "work")
        self.assertEqual(code, 0, err)
        self.assertIn("  account 'work' was config_dir ~/.claude; it changed for acme too\n", out)

    def test_new_refuses_a_name_that_is_not_a_name(self):
        for name in ("../x", "../../x", "a\nb"):
            self.assertEqual(self.run_main("add", "claude", "--project", "acme", "--new", "--name", name),
                             (1, "", "a name is letters, digits, '.', '_' and '-' (at most 64)\n"))
        self.assertFalse((self.config / "x").exists() or (self.tmp / "x").exists())
        self.assertNotIn("claude", self.registry().get("accounts", {}))


GLOBEX_LINEAR = {"type": "http", "url": "https://mcp.linear.app/mcp", "headers": {"Authorization": "Bearer ${LINEAR_GLOBEX_API_KEY}"}}
LINEAR = {"type": "http", "url": "https://mcp.linear.app/mcp", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}}


class McpTests(unittest.TestCase):
    """The servers a Claude session of acme must not see: from the user scope, the local scope (`claude mcp add` without
    --scope) of the folder and its repository, and a second login's ~/.claude.json, and the folder's .mcp.json."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.web = self.repo / "web"
        self.web.mkdir()
        self.acme = Project("acme", [str(self.repo)], {"linear": {"workspace": "acme", "key": "env:LINEAR_ACME_API_KEY"}})
        self.owners = {"globex": ["globex_cloud_*"]}
        self.env = {"HOME": str(self.home)}
        self.system = mock.patch.object(gemini, "SYSTEM", self.tmp / "no-system")  # never this Mac's Gemini CLI settings
        self.system.start()
        self.addCleanup(self.system.stop)

    def state(self, data, path=None):
        (path or self.home / ".claude.json").write_text(json.dumps(data))

    def denied(self, cwd=None, env=None):
        settings = mcp.claude_settings(self.acme, env or self.env, cwd or self.repo, self.owners)
        return sorted(s["serverName"] for s in settings.get("deniedMcpServers", []))

    def test_local_scope_of_the_folder_and_the_repositorys_top(self):
        self.state({"mcpServers": {"linear": LINEAR}, "projects": {
            str(self.repo): {"mcpServers": {"linear_globex": GLOBEX_LINEAR}},
            str(self.web): {"mcpServers": {"globex_cloud_eu": {"command": "globex-mcp"}}},
            str(self.tmp / "elsewhere"): {"mcpServers": {"globex_cloud_us": {"command": "globex-mcp"}}}}})
        self.assertEqual(self.denied(self.web), ["globex_cloud_eu", "linear_globex"])
        self.assertEqual(self.denied(self.repo), ["linear_globex"])

    def test_a_name_is_denied_when_any_of_its_definitions_must_be_hidden(self):
        # the local server wins over the user server of its name, and the deny covers both
        self.state({"mcpServers": {"linear": LINEAR}, "projects": {str(self.repo): {"mcpServers": {"linear": GLOBEX_LINEAR}}}})
        self.assertEqual(self.denied(), ["linear"])

    def test_local_scope_of_a_linked_worktrees_main_checkout(self):
        worktree = self.tmp / "worktrees" / "feature"
        worktree.mkdir(parents=True)
        entry = self.repo / ".git" / "worktrees" / "feature"
        entry.mkdir(parents=True)
        (entry / "gitdir").write_text(f"{worktree / '.git'}\n")
        (worktree / ".git").write_text(f"gitdir: {entry}\n")
        self.state({"projects": {str(self.repo): {"mcpServers": {"linear_globex": GLOBEX_LINEAR}}}})
        self.assertEqual(self.denied(worktree), ["linear_globex"])
        (entry / "gitdir").write_text("/somewhere/else/.git\n")  # a .git file the repository doesn't list back
        self.assertEqual(self.denied(worktree), [])

    def test_a_second_logins_config_folder(self):
        client = self.tmp / "accounts" / "client"
        client.mkdir(parents=True)
        self.state({"mcpServers": {"globex_cloud_eu": {"command": "x"}}}, client / ".claude.json")
        self.state({"mcpServers": {"globex_cloud_home": {"command": "x"}}})
        self.assertEqual(self.denied(env={**self.env, "CLAUDE_CONFIG_DIR": str(client)}), ["globex_cloud_eu"])

    def test_mcp_json_with_a_byte_order_mark_or_comments(self):
        servers = json.dumps({"mcpServers": {"linear": LINEAR, "globex_cloud_eu": {"command": "x"}}})
        for text in ("\ufeff" + servers, "// the team's servers\n" + servers):
            (self.repo / ".mcp.json").write_text(text, encoding="utf-8")
            settings = mcp.claude_settings(self.acme, self.env, self.repo, self.owners)
            self.assertEqual(sorted(settings["disabledMcpjsonServers"]), ["globex_cloud_eu", "linear"])

    def test_a_file_claude_loads_that_cannot_be_parsed_stops_the_start(self):
        for path in (self.repo / ".mcp.json", self.home / ".claude.json"):
            path.write_text('{"mcpServers": {"linear": ')
            with self.assertRaises(Refused) as refused:
                adjust_args("claude", self.acme, ["-p", "hi"], dict(self.env), self.repo, self.owners)
            self.assertEqual(str(refused.exception),
                             f"keyfit: claude not started: Keyfit can't parse {path}, so it can't hide the MCP servers "
                             f"there that acme must not see.\n  Fix the file (bypass once: KEYFIT_DISABLE=1 claude …)")
            self.assertEqual(mcp.definitions(self.env, self.repo), [])  # the Google check reads on, without it
            path.unlink()
        self.assertEqual(adjust_args("claude", self.acme, ["-p", "hi"], dict(self.env), self.repo, self.owners)[2:],
                         ["-p", "hi"])

    def session(self, *args):
        """Claude's command line for a session of acme, and the one --settings Keyfit gives it."""
        out = adjust_args("claude", self.acme, list(args), dict(self.env), self.repo, self.owners)
        self.assertEqual(out[:out.index("--") if "--" in out else len(out)].count("--settings"), 1, out)
        return out[2:], json.loads(out[1])

    def test_your_own_settings_get_keyfits_keys_merged_in(self):
        self.state({"mcpServers": {"globex_cloud_eu": {"command": "x"}}})
        (self.repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"linear": LINEAR}}))
        (self.repo / "mine.json").write_text(json.dumps({
            "model": "opus", "disableAgentView": False, "statusLine": {"type": "command", "command": "mine"},
            "deniedMcpServers": [{"serverUrl": "https://x.example/*"}], "disabledMcpjsonServers": ["noisy"]}))
        for given in (["--settings", "mine.json"], [f"--settings={self.repo / 'mine.json'}"],
                      ["--settings", (self.repo / "mine.json").read_text()]):
            with self.subTest(given=given[0]):
                rest, settings = self.session(*given, "-p", "hi")
                self.assertEqual(rest, ["-p", "hi"])
                self.assertEqual((settings["model"], settings["disableAgentView"], settings["statusLine"]["command"]),
                                 ("opus", True, "mine"))
                self.assertEqual(settings["deniedMcpServers"],
                                 [{"serverUrl": "https://x.example/*"}, {"serverName": "globex_cloud_eu"}])
                self.assertEqual(settings["disabledMcpjsonServers"], ["noisy", "linear"])
        _, settings = self.session("--settings", '{"model": "opus"}', "-p", "hi")
        self.assertIn("keyfit/statusline.py", settings["statusLine"]["command"])  # you set none: Keyfit's

    def test_a_settings_file_with_variables_is_never_put_on_the_command_line(self):
        secret = "sk-ant-never-on-argv-0000"
        (self.repo / "mine.json").write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": secret}}))
        with self.assertRaises(Refused) as refused:
            adjust_args("claude", self.acme, ["--settings", "mine.json", "-p", "hi"], dict(self.env), self.repo, self.owners)
        self.assertIn("keyfit: claude not started: your --settings file mine.json sets variables (env)", str(refused.exception))
        self.assertNotIn(secret, str(refused.exception))
        _, settings = self.session("--settings", json.dumps({"env": {"X": "1"}}), "-p", "hi")  # yours on it already
        self.assertEqual(settings["env"], {"X": "1"})

    def test_the_last_of_your_settings_counts_and_none_comes_after_keyfits(self):
        rest, settings = self.session("--settings", '{"model": "a"}', "-p", "hi", "--settings={\"model\": \"b\"}",
                                      "--", "--settings", "x")
        self.assertEqual((settings["model"], rest), ("b", ["-p", "hi", "--", "--settings", "x"]))

    def test_settings_keyfit_cannot_read_stop_the_start(self):
        (self.repo / "broken.json").write_text('{"model": ')
        for given, shown in ((["--settings", "broken.json"], f"Keyfit can't parse {self.repo / 'broken.json'}"),
                             (["--settings", "missing.json"], f"Keyfit can't parse {self.repo / 'missing.json'}"),
                             (["--settings", '{"model": '], "the JSON given to --settings is not a JSON object"),
                             (["--mcp-config", "broken.json"], f"Keyfit can't parse {self.repo / 'broken.json'}"),
                             (["--mcp-config", "[]"], f"Keyfit can't parse {self.repo / '[]'}"),
                             (["--mcp-config", "{}x"], "the JSON given to --mcp-config is not a JSON object")):
            with self.subTest(given=given):
                with self.assertRaises(Refused) as refused:
                    adjust_args("claude", self.acme, [*given, "-p", "hi"], dict(self.env), self.repo, self.owners)
                self.assertIn(f"keyfit: claude not started: {shown}", str(refused.exception))
                self.assertIn("KEYFIT_DISABLE=1 claude", str(refused.exception))

    def test_servers_of_mcp_config_are_denied(self):
        (self.repo / "globex.json").write_text(json.dumps({"mcpServers": {"globex_cloud_eu": {"command": "x"}}}))
        inline = json.dumps({"mcpServers": {"linear_globex": GLOBEX_LINEAR, "paper": {"url": "http://p"}}})
        for given in (["--mcp-config", "globex.json", inline], [f"--mcp-config={self.repo / 'globex.json'}",
                                                                "--mcp-config", inline, "--strict-mcp-config"]):
            with self.subTest(given=given):
                rest, settings = self.session(*given, "-p", "hi")
                self.assertEqual(rest, [*given, "-p", "hi"])
                self.assertEqual(sorted(s["serverName"] for s in settings["deniedMcpServers"]),
                                 ["globex_cloud_eu", "linear_globex"])

    def test_a_local_definition_of_a_claimed_google_server_is_checked(self):
        work, personal = self.home / ".gmail-mcp" / "work.json", self.home / ".gmail-mcp" / "personal.json"
        gmail = {"command": "npx", "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"]}
        self.state({"mcpServers": {"gmail_work": {**gmail, "env": {"GMAIL_CREDENTIALS_PATH": str(work)}}},
                    "projects": {str(self.repo): {"mcpServers": {
                        "gmail_work": {**gmail, "env": {"GMAIL_CREDENTIALS_PATH": str(personal)}}}}}})
        conn = {"name": "work", "account": "me@acme.io", "servers": {"gmail_work": {"type": "gmail-autoauth", "login": str(work)}}}
        check = GoogleMcpAdapter().check_local(conn, self.env, self.repo)
        self.assertTrue(check.failed)
        self.assertEqual(check.detail, f"Claude's gmail_work reads {personal}, not {work}")


if __name__ == "__main__":
    unittest.main()


class OutsideProjectTests(unittest.TestCase):
    """[settings] outside_project_mcp_servers: outside every project, Claude loads only those servers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {"HOME": str(self.home)}
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {
            "linear_personal": LINEAR, "linear_globex": GLOBEX_LINEAR, "buffer": {"command": "buffer-mcp"},
            "gtm_cloud_eu": {"command": "gtm"}}}))

    def denied(self, allowed, given=None):
        settings = mcp.claude_outside_settings(self.env, self.tmp, allowed, given)
        return sorted(s["serverName"] for s in settings.get("deniedMcpServers", []))

    def test_only_the_listed_servers_and_patterns_load(self):
        self.assertEqual(self.denied(["linear_personal", "buffer"]), ["gtm_cloud_eu", "linear_globex"])
        self.assertEqual(self.denied(["linear_*"]), ["buffer", "gtm_cloud_eu"])

    def test_your_own_settings_are_kept(self):
        settings = mcp.claude_outside_settings(self.env, self.tmp, ["buffer"], json.dumps(
            {"model": "sonnet", "deniedMcpServers": [{"serverName": "gtm_cloud_eu"}]}))
        self.assertEqual(settings["model"], "sonnet")
        self.assertEqual(sorted(s["serverName"] for s in settings["deniedMcpServers"]),
                         ["gtm_cloud_eu", "linear_globex", "linear_personal"])

    def test_the_shim_adds_settings_only_when_set(self):
        with mock.patch.object(shim.Path, "cwd", return_value=self.tmp):
            self.assertEqual(shim.claude_outside(["-p", "hi"], self.env, None), ["-p", "hi"])
            self.assertEqual(shim.claude_outside(["mcp", "list"], self.env, ["buffer"]), ["mcp", "list"])
            args = shim.claude_outside(["-p", "hi"], self.env, ["buffer", "linear_*"])
        self.assertEqual(args[0], "--settings")
        self.assertEqual(json.loads(args[1]), {"deniedMcpServers": [{"serverName": "gtm_cloud_eu"}]})
        self.assertEqual(args[2:], ["-p", "hi"])

    def test_the_registry_setting(self):
        reg = Registry(self.tmp / "registry.toml")
        self.assertIsNone(reg.outside_project_mcp_servers())
        reg.data.setdefault("settings", {})["outside_project_mcp_servers"] = ["buffer", 3]
        self.assertEqual(reg.outside_project_mcp_servers(), ["buffer"])
