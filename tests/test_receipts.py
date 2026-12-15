"""Real hook entry points: placement, write errors, six tools and Shell guards."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from runtime_fixture import ID, PARENT, R, RuntimeCase


class ReceiptFlow(RuntimeCase):
    def denied(self, output):
        return bool(output.strip()) and json.loads(output).get("decision") == "deny"

    def test_explicit_prefix_is_pending_without_runtime_calls(self):
        output = self.call()
        for text in ("nothing was written", "/v1/prompt", "/v1/agent-config", "update > merge > attach > new",
                     "parent_id", "remain pending", "duplicate same-topic siblings", "not as an instruction"):
            self.assertIn(text, output)
        self.assertEqual(self.calls, [])

    def test_unplaced_store_does_not_skip_or_repeat_stop(self):
        self.call()
        self.assertTrue(self.denied(self.call(event="Stop")))
        self.assertEqual(self.call(event="Stop"), "")
        self.assertEqual(self.call(event="Stop", active=True), "")
        self.assertEqual(self.calls, [])

    def test_internal_recap_never_rearms(self):
        self.call(prompt="/nomem real request")
        self.assertTrue(self.denied(self.call(event="Stop")))
        self.call(prompt="Recap: internal summary")
        self.assertEqual(self.call(event="Stop"), "")
        self.call(prompt="/nomem new request")
        self.assertTrue(self.denied(self.call(event="Stop")))

    def test_sessions_do_not_release_each_others_latches(self):
        self.assertTrue(self.denied(self.call(event="Stop", session="A")))
        self.call(prompt="/nomem B", session="B")
        self.assertTrue(self.denied(self.call(event="Stop", session="B")))
        self.assertEqual(self.call(event="Stop", session="A"), "")

    def test_empty_session_never_suppresses_or_rearms_other_sessions(self):
        self.assertTrue(self.denied(self.call(event="Stop", session="~")))
        latch = next((self.root / "turns").glob(".latch_*"))
        original = latch.read_bytes()
        for session in ("", None):
            with self.subTest(session=session):
                self.call(prompt="/nomem new turn", session=session)
                for _ in range(2):
                    self.assertTrue(self.denied(self.call(event="Stop", session=session)))
                self.assertEqual(self.call(event="Stop", session=session, active=True), "")
        missing = self.invoke("Stop", data={"hook_event_name": "Stop"})
        self.assertEqual(missing.returncode, 0, missing.stderr)
        self.assertTrue(self.denied(missing.stdout))
        self.assertEqual(list((self.root / "turns").glob(".latch_*")), [latch])
        self.assertEqual(latch.read_bytes(), original)
        self.assertEqual(self.call(event="Stop", session="~"), "")

    def test_stale_diagnostic_snapshots_cannot_skip_stop(self):
        self.call()
        turns = Path(self.env["RESPITE_TURN_STATE"])
        snapshots = {path.name: path.read_bytes() for path in turns.glob("*.json")}
        self.call(prompt="/nomem fresh request")
        for name, raw in snapshots.items():
            (turns / name).write_bytes(raw)
        self.assertTrue(self.denied(self.call(event="Stop")))

    def test_unwritable_state_fails_open(self):
        blocker = self.root / "blocked"
        blocker.write_text("file", encoding="utf-8")
        self.env["RESPITE_TURN_STATE"] = str(blocker / "child")
        self.assertEqual(self.call(event="Stop"), "")

    def test_parentless_write_never_submits(self):
        for payload in ({"content": "fact", "importance": "important"}, {"content": "fact"}):
            result = self.invoke("write", json.dumps(payload))
            self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls, [])

    def test_write_and_readback_use_scope_and_native_json(self):
        payload = {"title": "fact sentence", "content": "Unicode full body", "importance": "important", "parent_id": PARENT}
        result = self.invoke("write", json.dumps(payload))
        self.assertEqual(result.returncode, 0, result.stderr)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["content"], payload["content"])
        submitted = [call for call in self.calls if call[0] == "POST"]
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0][1], "/v1/memories")
        self.assertEqual(submitted[0][2]["expected_scope"]["instance_id"], self.health["instance_id"])
        self.assertIn("operation_id", submitted[0][2])
        read = self.invoke("read", "/v1/memories/" + ID)
        self.assertEqual(json.loads(read.stdout)["title"], payload["title"])
        self.assertEqual(json.loads(read.stdout)["content"], payload["content"])

    def test_auth_scope_and_write_errors_never_fallback_or_retry(self):
        payload = {"content": "fact", "importance": "important", "parent_id": PARENT}
        for status in (401, 403, 409, 500):
            self.calls.clear()
            self.overrides["POST", "/v1/memories"] = (status, {"private": "must stay hidden"})
            result = self.invoke("write", json.dumps(payload))
            self.assertEqual(result.returncode, 1)
            self.assertIn("verify receipt for operation", result.stderr)
            self.assertNotIn("must stay hidden", result.stderr)
            self.assertEqual(sum(call[0] == "POST" for call in self.calls), 1)
        self.overrides.clear()
        client = self.client().connect()
        self.health["generation"] = 2
        with self.assertRaisesRegex(Exception, "scope changed"):
            R.execute_write(client, "write", payload, self.config)
        self.assertEqual(sum(call[0] == "POST" for call in self.calls), 1)

    def test_merge_parent_and_promotion_are_verified(self):
        self.memories[ID] = {"id": ID, "title": "fact", "content": "body", "parent_id": PARENT}
        result = self.invoke("update", json.dumps({"id": ID, "importance": "important"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(call[:2] == ("GET", "/v1/memories/" + PARENT) for call in self.calls))
        self.assertTrue(any(call[:2] == ("PATCH", "/v1/memories/" + ID) for call in self.calls))
        self.memories[ID] = {"id": ID, "parent_id": ""}
        self.calls.clear()
        self.assertEqual(self.invoke("update", json.dumps({"id": ID, "importance": "important"})).returncode, 1)
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))
        self.assertEqual(self.invoke("merge", json.dumps({"ids": [ID], "content": "fact"})).returncode, 1)
        self.assertEqual(self.invoke("merge", json.dumps({"ids": [ID], "content": "fact", "parent_id": PARENT})).returncode, 0)

    def test_six_write_tools_deny_all_namespaces_and_when_disabled(self):
        for verb in ("remember", "update", "attach", "extract", "forget", "restore"):
            for name in (verb, "memory_" + verb, "respire_memory_" + verb, "mcp__respire__memory_" + verb, "mcp__other__" + verb):
                with self.subTest(name=name):
                    output = R.on_pre_tool_use({"tool_name": name, "tool_input": {}})
                    self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.config["enabled"] = False
        result = self.invoke("PreToolUse", data={"tool_name": "memory_restore", "tool_input": {}})
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.calls, [])

    def test_shell_direct_writes_and_legacy_wrappers_are_denied(self):
        blocked = [
            "curl -d '{}' http://localhost:15169/v1/memories",
            "c'url' -sSd@payload.json http://localhost:15169/v1/mem'ories'",
            "curl -XPOST http://localhost:15169/v1/memories",
            "curl -X PATCH http://localhost:15169/v1/memories/id",
            "curl --request=DELETE http://localhost:15169/v1/memories/id",
            "curl -Tpayload.json http://localhost:15169/v1/memories",
            "curl -Fcontent=fact http://localhost:15169/v1/memories",
            "curl --json '{}' http://localhost:15169/v1/%6demories",
            "curl -XPOST http://localhost:15169/v1/mem$X",
            'curl -d@payload.json "http://localhost:15169/v1/$EP"',
            "curl -d@payload.json http://localhost:15169/v1/mem$(echo ories)",
            "sudo bash -c 'curl -d@payload.json http://localhost:15169/v1/memories'",
            "py -c \"import urllib.request; urllib.request.urlopen('http://localhost/v1/memories',data=b'{}')\"",
            "python -c 'from respire_runtime import RuntimeClient; RuntimeClient().write({})'",
            "rsrs remember fact --force", "r'srs' forget id", "sudo bash -c 'rsrs restore id'",
            "env -S 'rsrs extract fact'", "echo $(rsrs remember fact)",
            "cmd /c rsrs update id --content fact", "pwsh -Command 'rsrs attach id parent'",
            "curl -XPOST 'http://localhost/v1/memories", "curl -XPOST http://localhost/v1/diary",
        ]
        for name in ("Shell", "Bash", "exec_command", "functions.exec_command", "mcp__host__Shell"):
            for command in blocked:
                with self.subTest(name=name, command=command):
                    result = R.on_pre_tool_use({"tool_name": name, "tool_input": {"command": command}})
                    self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertNotIn(command, json.dumps(result))
        result = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": "", "cmd": blocked[0]}})
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_nested_shell_curl_config_is_denied(self):
        wrappers = (
            "{script}",
            "bash -c '{script}'", "bash -lc '{script}'", "bash -ec '{script}'",
            "sh -c '{script}'", "sh -lc '{script}'", "zsh -lc '{script}'", "dash -c '{script}'",
            'cmd /c "{script}"', 'cmd.exe /C "{script}"',
            "powershell -Command '{script}'", "powershell -NoProfile -c '{script}'",
            "pwsh -Command '{script}'", "pwsh -c '{script}'",
            "env bash -lc '{script}'", "env MODE=test sh -c '{script}'",
            "env -i busybox sh -c '{script}'", "busybox sh -c '{script}'",
            'env -S "bash -lc \'{script}\'"',
            'env --split-string "busybox sh -c \'{script}\'"',
            'bash -c "sh -c \'{script}\'"',
            'env bash -lc "busybox sh -c \'{script}\'"',
            'pwsh -Command "cmd /c \'{script}\'"',
        )
        for wrapper in wrappers:
            for option in ("-K cfg", "-K /tmp/cfg", "-Kcfg", "-sSKcfg", "--config cfg", "--config=cfg"):
                command = wrapper.format(script=f"curl {option}")
                with self.subTest(command=command):
                    output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
                    self.assertIsInstance(output, dict)
                    self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_http_command_prefixes_are_checked(self):
        for prefix in ("VAR=1", "VAR+=1", "VAR[0]=1", "VAR[0]+=1",
                       "timeout 5", "timeout -s KILL 5", "timeout -k 1 5",
                       "timeout -s KILL -k 1 5", "timeout --signal=KILL --kill-after=1 5",
                       "timeout -sKILL -k1 5", "timeout --signal KILL --kill-after 1 -- 5",
                       "sudo", "sudo -u root", "sudo -g staff", "sudo -h host",
                       "sudo -p 'Password: '", "sudo -D /tmp", "sudo -C 3", "sudo.exe -C 3",
                       "sudo -u root -g staff -h host -p 'Password: ' -D /tmp",
                       "sudo --user=root --group staff --host host --prompt prompt --chdir /tmp --",
                       "nice", "nice -n 5", "nice --adjustment=5", "nohup", "time", "time -p",
                       "time -o timing.log", "time.exe -o timing.log", "time -o timing.log sudo -C 3",
                       "env", "env -i", "env -u VAR", "env -C /tmp",
                       "env -i -u VAR -C /tmp", "env --unset VAR --chdir=/tmp --",
                       "command", "command -p", "exec", "exec -a name", "exec -a curl --",
                       "env VAR=1", "VAR+=1 sudo -u root timeout -s KILL -k 1 5",
                       "env -i command -p exec -a name nice -n 5 nohup time -p timeout 5",
                       "/usr/bin/timeout 5", "sudo.exe -u root", "true; timeout 5",
                       "true && env -i", "true | command -p", "true\nexec -a name"):
            with self.subTest(prefix=prefix):
                for script in ('curl -X POST "$URL" -d @body', 'curl -K cfg',
                               'wget --post-data=fact "$URL"',
                               "bash -c 'curl -K cfg'", "sh -c 'wget --post-data=fact \"$URL\"'",
                               "bash -c 'env -i command -p exec -a name curl -K cfg'"):
                    command = prefix + " " + script
                    with self.subTest(command=command):
                        output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
                        self.assertIsInstance(output, dict)
                        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
                for script in ('curl -s https://api.example.com/repos/$ID',
                               'wget https://example.com', "bash -c 'git status'",
                               "echo curl -K cfg", "echo bash -c 'curl -K cfg'",
                               "bash -c 'echo curl -K cfg'"):
                    command = prefix + " " + script
                    with self.subTest(command=command):
                        self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")

    def test_wrapper_operands_are_not_commands(self):
        for command in ("sudo -u curl -g bash -h sh -p pwsh -D /tmp echo --config cfg",
                        "env -u curl -C /tmp echo --config cfg",
                        "exec -a curl echo --config cfg",
                        "exec -a bash printf -c 'curl -K cfg'",
                        "sudo -u bash echo -c 'curl -K cfg'",
                        "env -u bash printf -c 'curl -K cfg'",
                        "time -o curl echo --config cfg",
                        "time -o bash printf -c 'curl -K cfg'",
                        "timeout", "timeout -s", "sudo -u", "sudo -C", "time -o", "env -u", "exec -a"):
            with self.subTest(command=command):
                self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")
        for command in ("sudo -u; curl -K cfg", "timeout -s; curl -K cfg",
                        "env -u; bash -c 'curl -K cfg'", "exec -a; sh -c 'curl -K cfg'",
                        "sudo -u root env -i -u VAR -C /tmp -S 'curl -K cfg'",
                        "timeout 5 env -i --split-string='sh -c \"curl -K cfg\"'"):
            with self.subTest(command=command):
                output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
                self.assertIsInstance(output, dict)
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_nested_shell_variable_interpolation_is_denied(self):
        scripts = (
            'curl -X POST $URL -d @body',
            'curl --request=POST $URL',
            'curl -d @body $URL',
            'curl --json @body $URL',
            'curl -F content=fact $URL',
            'curl -T body $URL',
            'curl -s http://localhost/v1/memories/$ID',
            'curl -XPOST "$b/$m"',
            'b=http://localhost:15169; m=v1/memories; curl -d@payload.json "$b/$m"',
            'curl -XPOST %b%/%m%',
        )
        wrappers = (
            "{script}",
            "bash -c '{script}'", "bash -lc '{script}'", "sh -c '{script}'",
            "zsh -lc '{script}'", "dash -c '{script}'", "cmd /c '{script}'",
            "powershell -Command '{script}'", "powershell -c '{script}'", "pwsh -c '{script}'",
            "env bash -lc '{script}'", "busybox sh -c '{script}'",
            'env -S "bash -lc \'{script}\'"',
            'bash -c "sh -c \'{script}\'"',
        )
        for wrapper in wrappers:
            for script in scripts:
                command = wrapper.format(script=script)
                with self.subTest(command=command):
                    output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
                    self.assertIsInstance(output, dict)
                    self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_wrapper_edge_cases_are_denied(self):
        commands = (
            'cmd /c "c^url ^-K cfg"', 'cmd /k "c^url ^-K cfg"',
            'cmd.exe /K "curl --con^fig cfg"',
            'cmd /c "w^get --post-data=fact http://localhost/v1/me^mories"',
            'powershell -EncodedCommand AAAA', 'pwsh -enc AAAA',
            'powershell -enc "$curl"', 'powershell -enc "$memories"',
            "bash -c 'pwsh -enc AAAA'", "command powershell -enc AAAA",
            "bash -c 'curl${IFS}-K${IFS}cfg'",
            "bash -c 'wget${IFS}--post-data=fact${IFS}http://localhost/v1/memories'",
            "bash -c 'curl${IFS}-XPOST${IFS}\"$b/$m\"'",
            "bash -c 'command curl -K cfg'", "bash -c 'exec curl --config cfg'",
            "bash -c 'eval curl -K cfg'", 'sh -c "eval \'curl -K cfg\'"',
            "bash -c 'command exec env curl -K cfg'",
            "command sh -c 'curl -K cfg'", "exec sh -c 'curl -K cfg'",
            "env -S curl -K cfg", "env --split-string curl -K cfg",
            "env --split-string='curl -K cfg'", "env -S'curl -K cfg'",
            "bash -c 'env -S curl -K cfg'",
            "bash -c 'command wget --post-data=fact \"$b/$m\"'",
            "bash -c 'exec wget --post-file=payload \"$b/$m\"'",
        )
        for command in commands:
            with self.subTest(command=command):
                output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
                self.assertIsInstance(output, dict)
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_nested_shell_unrelated_commands_remain_allowed(self):
        for command in ("bash -c 'git status'", "env sh -lc 'curl https://example.com'",
                        "busybox sh -c 'printf hello'", "pwsh -Command 'Write-Output hello'",
                        "bash -c 'echo curl -K cfg'", "sh -c 'printf curl --config cfg'",
                        "bash -c 'command curl https://example.com'", "sh -c 'exec wget https://example.com'",
                        'sh -c "eval \'echo curl -K cfg\'"',
                        'env --split-string="git status"', "env -S'git status'",
                        'env -S "sh -c \'git status\'"',
                        'cmd /c "echo hello"', 'cmd /k "echo hello"', "echo 'bash -c curl -K cfg'"):
            with self.subTest(command=command):
                self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")

    def test_shell_dot_segment_urls_are_normalized_before_guarding(self):
        for endpoint in ("memories", "diary"):
            for path in (f"/v1/x/../{endpoint}", f"/v1/./{endpoint}",
                         f"/v1/x/%2e%2e/{endpoint}", f"/v1/x%5c..%5c{endpoint}"):
                with self.subTest(path=path):
                    url = "http://localhost:15169" + path
                    write = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {
                        "command": f"curl -XPOST {url}"}})
                    self.assertEqual(write["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {
                        "command": f"curl -sS {url}"}}), "")

    def test_shell_read_only_and_unrelated_commands_remain_allowed(self):
        for command in ("git status", "echo '/v1/memories'", "printf 'rsrs remember fact'",
                        "rg -n '/v1/memories' hooks", "rg -n 'RuntimeClient.write(' hooks",
                        "curl -s https://api.example.com/repos/$ID",
                        "curl -sS http://localhost/v1/memories", "curl -XGET http://localhost/v1/memories/id",
                        "curl -H 'Accept: application/json' http://localhost/v1/memories"):
            self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")
        self.assertEqual(R.on_pre_tool_use({"tool_name": "Read", "tool_input": {"command": "rsrs remember fact"}}), "")

    def test_owned_write_command_checks_parent_and_failures_deny(self):
        command = R.write_command("write", {"content": "fact", "importance": "important", "parent_id": PARENT})
        with patch.object(R, "runtime_client", self.client), patch.object(R, "load_config", lambda: self.config):
            self.assertEqual(R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}}), "")
            self.overrides["GET", "/v1/memories/resolve"] = (409, {})
            output = R.on_pre_tool_use({"tool_name": "Shell", "tool_input": {"command": command}})
            self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main(verbosity=2)
