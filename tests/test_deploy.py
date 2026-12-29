"""Exercise deploy.sh without SSH, Docker, or a live server."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


DEPLOY = Path(__file__).resolve().parents[1] / "deploy.sh"

# Transport shim: only translate the remote destination into a temporary local
# directory. When rsync is available (including CI), use its real copy/exclude
# semantics. Otherwise emulate just the flags used by deploy.sh.
RSYNC = """#!/usr/bin/env python3
import fnmatch
import os
from pathlib import Path
import shutil
import sys

args = sys.argv[1:]
host = "test@offline:"
dest = args[-1]
assert dest.startswith(host), dest
target = Path(dest[len(host):])
assert target.is_relative_to(Path(os.environ["DEPLOY_TEST_SERVER"])), target
args[-1] = str(target)

real = os.environ.get("DEPLOY_TEST_REAL_RSYNC")
if real:
    os.execv(real, [real, *args])

excludes = []
sources = []
ignore_existing = False
i = 0
while i < len(args) - 1:
    arg = args[i]
    if arg == "--exclude":
        i += 1
        excludes.append(args[i])
    elif arg == "--ignore-existing":
        ignore_existing = True
    elif arg == "-rtv":
        pass
    else:
        assert not arg.startswith("-"), arg
        sources.append(arg)
    i += 1
assert sources, "rsync must not run without a local source"

def copy_one(src, dst):
    if ignore_existing and dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)

for name in sources:
    source = Path(name)
    if source.is_dir():
        for src in source.rglob("*"):
            rel = src.relative_to(source)
            if any(fnmatch.fnmatch(str(rel), pat)
                   or any(fnmatch.fnmatch(part, pat) for part in rel.parts)
                   for pat in excludes):
                continue
            if src.is_file():
                copy_one(src, target / rel)
    else:
        copy_one(source, target / source.name)
"""


class DeployProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.local = base / "local"
        self.remote = base / "remote"
        fakebin = base / "bin"
        for path in (self.local, self.remote, fakebin):
            path.mkdir()

        shutil.copy2(DEPLOY, self.local / "deploy.sh")
        for path in (self.local, self.remote):
            (path / "hevy").mkdir()
        # Synthetic documents only, never read a real profile or credential.
        (self.local / "app.py").write_text("# new code\n")
        (self.remote / "app.py").write_text("# old code\n")
        os.utime(self.remote / "app.py", (1, 1))
        # SSH is intentionally a harmless no-op: the fake server's directories
        # already exist, and nothing should be able to restart a live service.
        ssh = fakebin / "ssh"
        ssh.write_text("#!/bin/sh\nexit 0\n")
        rsync = fakebin / "rsync"
        rsync.write_text(RSYNC)
        ssh.chmod(0o755)
        rsync.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
            "DEPLOY_TEST_SERVER": str(self.remote),
            "DEPLOY_TEST_REAL_RSYNC": shutil.which("rsync") or "",
            "HD_SOCK": str(base / "unused-ssh-socket"),
        }

    def deploy(self):
        subprocess.run(
            ["sh", str(self.local / "deploy.sh"), "test@offline", str(self.remote)],
            env=self.env, check=True, capture_output=True, text=True,
        )
        self.assertEqual((self.remote / "app.py").read_text(), "# new code\n")

    def test_existing_server_profile_survives_redeploy(self):
        (self.local / "settings.json").write_text('{"theme": "light"}')
        (self.local / "profile.json").write_text('{"name": "local fixture"}')
        (self.remote / "profile.json").write_text('{"name": "server fixture"}')
        self.deploy()
        self.assertEqual((self.remote / "profile.json").read_text(),
                         '{"name": "server fixture"}')

    def test_first_deploy_seeds_profile_and_redeploy_preserves_it(self):
        (self.local / "profile.json").write_text('{"name": "initial fixture"}')
        self.deploy()
        self.assertEqual((self.remote / "profile.json").read_text(),
                         '{"name": "initial fixture"}')
        (self.remote / "profile.json").write_text('{"name": "edited on server"}')
        (self.local / "profile.json").write_text('{"name": "changed locally"}')
        self.deploy()
        self.assertEqual((self.remote / "profile.json").read_text(),
                         '{"name": "edited on server"}')

    def test_deploy_with_no_local_state(self):
        self.deploy()
        self.assertFalse((self.remote / "profile.json").exists())

    def test_existing_remote_profile_survives_without_local_profile(self):
        (self.remote / "profile.json").write_text('{"name": "server only"}')
        self.deploy()
        self.assertEqual((self.remote / "profile.json").read_text(),
                         '{"name": "server only"}')

    def test_existing_state_copy_behavior_is_unchanged(self):
        (self.local / "settings.json").write_text('{"theme": "light"}')
        (self.remote / "settings.json").write_text('{"theme": "dark"}')
        (self.local / "data.json").write_text('{"demo": true}')
        self.deploy()
        self.assertEqual((self.remote / "settings.json").read_text(),
                         '{"theme": "dark"}')
        self.assertEqual((self.remote / "data.json").read_text(),
                         '{"demo": true}')


if __name__ == "__main__":
    unittest.main()
