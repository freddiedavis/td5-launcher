"""A bare repo in a temporary folder standing in for GitHub, for the update tests and screens."""
import os
import subprocess


class FakeGitHub:
    """A bare repo as GitHub, a working copy to commit from, and the Pi's ~/td5-launcher."""

    def __init__(self, root, app):
        self.root, self.app = root, app
        self.bare = root / "gh" / "td5-launcher.git"
        self.work = root / "work"
        self.n = 0
        self.git("init", "-q", "--bare", "-b", "main", str(self.bare), cwd=root)
        self.git("clone", "-q", str(self.bare), str(self.work), cwd=root)

    def git(self, *args, cwd=None):
        # The user's own git config (signing, hooks) stays out of it.
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
               "GIT_AUTHOR_DATE": f"2026-12-{max(self.n, 1):02d}T12:00:00+0000",
               "GIT_COMMITTER_DATE": f"2026-12-{max(self.n, 1):02d}T12:00:00+0000"}
        r = subprocess.run(["git", *args], cwd=cwd or self.work, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def commit(self, subject, launcher=None, readme=None, branch="main"):
        """Commit and push; the commit's id."""
        self.n += 1
        if launcher is not None:
            (self.work / "launcher.py").write_bytes(launcher)
        if readme is not None:
            (self.work / "README.md").write_text(readme)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", subject)
        self.git("push", "-q", "origin", f"HEAD:{branch}")
        return self.git("rev-parse", "HEAD")

    def set_up(self, branch="main"):
        """What td5-setup.sh step 7 leaves: a full clone following one branch."""
        self.git("clone", "-q", "--branch", branch, str(self.bare), str(self.app / "repo"), cwd=self.root)

    def install(self, data):
        (self.app / "launcher.py").write_bytes(data)

    def installed(self):
        return (self.app / "launcher.py").read_bytes()

    def backups(self):
        return sorted(p.name for p in (self.app / "backups").glob("launcher-*.py"))
