"""Test double for SSHService that runs commands in a local bash.

Lets the remote manifest store (mkdir/base64/ls/cat/rm over SSH) be tested
against a temporary directory instead of a real DB server.
"""
import shutil
import subprocess

import pytest

BASH = shutil.which("bash")
requires_bash = pytest.mark.skipif(BASH is None, reason="bash not available")


class LocalShellSSH:
    def __init__(self):
        self.commands = []

    async def execute_command(self, host, username, password, command, **kwargs):
        self.commands.append({"host": host, "username": username, "command": command})
        proc = subprocess.run([BASH, "-c", command], capture_output=True)
        return {
            "success": proc.returncode == 0,
            "stdout": proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n"),
            "stderr": proc.stderr.decode("utf-8", "replace"),
        }
