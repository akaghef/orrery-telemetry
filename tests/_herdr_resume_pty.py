"""Run generated provider resume commands in a disposable native Herdr PTY."""

import os

import pytest

from _herdr_fixture import running_herdr, wait_until


class ResumePty:
    def __init__(self, client):
        self.client = client

    def launch(self, cwd, argv, environment, completion):
        inherited = {
            key: value for key, value in os.environ.items()
            if key in {"HOME", "PATH", "SHELL", "ZDOTDIR", "AGENTSTACK_LABEL_PREFIX"}
            or key.startswith(("FAKE_", "EXPECTED_"))
        }
        command = '''
status=0
"$@" || status=$?
printf '%s\n' "$status" > "$ORRERY_TEST_COMPLETION"
exec /bin/sleep 120
'''
        return self.client.launch(
            "Resume fixture", cwd, ["/bin/bash", "-c", command, "resume-test", *argv],
            {**inherited, **environment, "AGENTSTACK_HERDR_SOCKET": str(self.client.path),
             "ORRERY_TEST_COMPLETION": str(completion)},
        )

    def recent_output(self, target):
        return self.client.read(target, source="recent", lines=80)

    def exit_status(self, target, completion, *, timeout=10):
        try:
            return int(wait_until(lambda: completion.read_text().strip() if completion.is_file()
                                  else None, timeout=timeout))
        except AssertionError as error:
            raise AssertionError(self.recent_output(target)) from error

    def wait_for(self, probe, *, timeout=10):
        return wait_until(probe, timeout=timeout)


@pytest.fixture
def resume_pty(monkeypatch):
    with running_herdr() as (_, client):
        monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(client.path))
        yield ResumePty(client)
