"""Native JSON keeps Unicode and terminal labels separate from process evidence."""

import sys

import pytest

from _herdr_fixture import running_herdr, wait_until


@pytest.mark.parametrize('title', ['✳ 作業中 | one row', r'title with \037 inside'])
def test_herdr_snapshot_keeps_terminal_title_intact(title):
    with running_herdr() as (root, client):
        program = (
            'import sys,time; '
            'sys.stdout.write("\\x1b]0;" + sys.argv[1] + "\\x07ready\\n"); '
            'sys.stdout.flush(); time.sleep(60)'
        )
        target = client.launch('Fixture', root, [sys.executable, '-c', program, title])

        def observed_title():
            return next((pane for pane in client.snapshot()['panes']
                         if pane['terminal_id'] == target.terminal_id and pane['terminal_title'] == title), None)

        pane = wait_until(observed_title)
        assert pane['pane_id'] == target.pane_id
        assert pane['workspace_id'] == target.workspace_id
        assert pane['terminal_title'] == title
        assert client.refresh(target).pid == target.pid
