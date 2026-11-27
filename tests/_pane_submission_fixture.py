"""Replay captured editor screens against the terminal-neutral submission state machine."""

from pathlib import Path
import re
import runpy


ROOT = Path(__file__).resolve().parents[1]
METADATA = ('#{socket_path}\t#{pid}\t#{pane_id}\t#{pane_pid}\t#{cursor_y}\t#{pane_in_mode}'
            '\t#{cursor_x}\t#{bracket_paste_flag}\t#{pane_current_command}')


def load_submission():
    submission = runpy.run_path(str(ROOT / 'bin/lib/pane_submission.py'))
    execute = submission['submit_terminal']
    environment = execute.__globals__

    def frame(metadata, lines, pane):
        fields = metadata.split('\t')
        if (len(fields) != 9 or fields[2] != pane or not re.fullmatch(r'%[0-9]+', pane)
                or not all(fields[i].isdigit() for i in (1, 3, 4, 5, 6))):
            return None
        server, process, cursor, mode, column = map(int, (fields[1], *fields[3:7]))
        base = (Path(fields[0]), server, pane, process)
        bracketed = fields[7] == '1' if fields[7] else None
        return submission['frame_from_screen'](
            base, lines, cursor=cursor, column=column, mode=bool(mode),
            bracketed=bracketed, command=fields[8],
        )

    def capture(command, pane):
        result = command('display-message', '-p', '-t', pane, METADATA, ';', 'capture-pane', '-e', '-p', '-t', pane)
        if result.returncode:
            return None
        metadata, separator, screen = result.stdout.partition('\n')
        return frame(metadata, screen.splitlines(), pane) if separator else None

    class RecordedEditor:
        def __init__(self, command, pane):
            self.command = command
            self.pane = pane

        def capture(self):
            return environment['capture'](self.command, self.pane)

        def prepare(self, text):
            return self.command('load-buffer', '-b', 'test-draft', '-', input=text).returncode == 0

        def paste(self, text):
            return self.command('paste-buffer', '-r', '-p', '-d', '-b', 'test-draft', '-t', self.pane).returncode == 0

        def press_key(self, key):
            return self.command('send-keys', '-t', self.pane, {'tab': 'Tab', 'enter': 'C-m'}[key]).returncode == 0

        def discard(self):
            self.command('delete-buffer', '-b', 'test-draft')

    def submit(command, admit, pane, text, **kwargs):
        return execute(RecordedEditor(command, pane), admit, text, **kwargs)

    environment['capture'] = capture
    submission.update(frame=frame, submit=submit)
    return submission
