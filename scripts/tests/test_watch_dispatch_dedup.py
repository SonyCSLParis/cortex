#!/usr/bin/env python3
"""Regression: watch.sh alert / note-to-self dispatch must not double-send.

Extracts the real dispatch block from scripts/watch.sh and runs it with
stubbed messengers (no network). Covers the 2026-11-04 duplicate Telegram
reply bug: a successful alert suppresses the note-to-self fallback only when
the alert went out on the same channel the note-to-self arrived on.
Usage: python3 scripts/tests/test_watch_dispatch_dedup.py [path/to/watch.sh]
"""
from pathlib import Path
import subprocess
import sys

default = Path(__file__).resolve().parents[1] / 'watch.sh'
source = Path(sys.argv[1] if len(sys.argv) > 1 else default).read_text()
start = source.index('    note_to_self_inbound=0\n')
end = source.index('    wake_state_label=', start)
block = source[start:end]
stubs = r'''
set -eu
WATCH_SIGNAL_INBOUND_COUNT=1
WATCH_SIGNAL_INBOUND=fixture
watch_state=alert
message=answer
summary=answer
incident_transition=new
messenger_reply_sent="$4"
watch_has_note_to_self_instruction() { return 0; }
watch_note_to_self_reply_channel() { printf '%s' "$INBOUND"; }
send_external_auto_replies() { :; }
watchlist_routine_channel() { printf '%s' "$ROUTINE"; }
should_send_signal() { return 0; }
send_telegram() {
  if [[ "$FAIL_FIRST" == 1 && "$ATTEMPTS" == 0 ]]; then
    ATTEMPTS=$((ATTEMPTS+1)); return 1
  fi
  ATTEMPTS=$((ATTEMPTS+1)); printf 'SENT telegram\n'
}
send_signal() { printf 'SENT signal\n'; }
send_channel_reply() { case "$1" in telegram) send_telegram "$2";; signal) send_signal "$2";; esac; }
signal_reply_text() { printf '%s' "$1"; }
append_activity_log() { :; }
log() { :; }
INBOUND="$1" ROUTINE="$2" FAIL_FIRST="$3" ATTEMPTS=0
'''
cases=[
 ('telegram', 'telegram', '0', '', ['telegram']),
 ('signal', '', '0', '', ['signal']),
 ('telegram', '', '0', '', ['signal','telegram']),
 ('signal', 'telegram', '0', '', ['telegram','signal']),
 ('telegram', 'telegram', '1', '', ['telegram']),
 ('telegram', '', '0', 'telegram', ['signal']),
 ('telegram', '', '0', 'signal', ['signal','telegram']),
]
failed=0
for incoming,routine,fail,marker,expected in cases:
    p=subprocess.run(['bash','-c',stubs+block,'fixture',incoming,routine,fail,marker],capture_output=True,text=True)
    got=[line.removeprefix('SENT ') for line in p.stdout.splitlines() if line.startswith('SENT ')]
    ok=p.returncode==0 and got==expected
    print(('PASS' if ok else 'FAIL'), f'inbound={incoming},routine={routine or "signal"},first_failure={fail},marker={marker or "none"}: {got}')
    if not ok:
        failed+=1
        if p.stderr: print(p.stderr)
if not failed:
    print('ok: watch dispatch dedup')
sys.exit(bool(failed))
