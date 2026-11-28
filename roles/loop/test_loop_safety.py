#!/usr/bin/env python3
"""Loop boundary regressions: fixture configs and fake CLIs, no model or GPU calls."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def function(name):
    return re.search(r'^' + name + r'\(\) \{\n.*?^\}',
                     (ROOT / 'scripts/start_agent.sh').read_text(), re.M | re.S)[0]


class LoopSafetyTests(unittest.TestCase):
    def setUp(self):
        # Keep fixtures outside /tmp: generic launchers replace /tmp with tmpfs.
        self.temp = tempfile.TemporaryDirectory(prefix='.loop-safety-', dir=ROOT)
        self.root = Path(self.temp.name)
        shutil.copytree(ROOT / 'roles', self.root / 'roles')
        for directory in ['scripts', 'config', 'projects/example', 'agents/teacher/inbox',
                          'agents/student/missions', 'agents/student/inbox', 'bin', 'stage']:
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.config = self.root / 'agents/teacher/config.env'
        self.config.write_text('')
        (self.root / 'agents/student/config.env').write_text('')
        (self.root / 'scripts/start_agent.sh').write_text('#!/bin/sh\nprintf "launcher readable\\n"\n')
        (self.root / 'config/cortex_defaults.sh').write_text('# fixture defaults\n')
        self.fence('example')
        self.preamble = '\n'.join(function(name) for name in [
            'extract_command_control_field', 'extract_command_block', 'paths_overlap',
            'append_unique_path', 'append_rw_paths_from_spec'])
        self.preamble += '''
source "$SOURCE_ROOT/scripts/bash_compat.sh"
source "$SOURCE_ROOT/roles/sandbox.sh"
source "$SOURCE_ROOT/roles/worker.sh"
'''

    def tearDown(self):
        self.temp.cleanup()

    def fence(self, name):
        path = self.root / f'agents/student/missions/{name}.env'
        path.write_text('STUDENT_RW_PATHS="${CORTEX_DIR}/projects/example"\n')

    def shell(self, script, check=True, **env):
        result = subprocess.run(['bash', '-eu', '-c', self.preamble + '\n' + script],
            env={**os.environ, 'SOURCE_ROOT': str(ROOT), 'CORTEX_DIR': str(self.root), **env},
            text=True, capture_output=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_same_selection_with_quotes_export_comments_and_last_assignment(self):
        for text in ['TEACHER_MISSION=example', 'TEACHER_MISSION="example"',
                     "TEACHER_MISSION='example' # chosen mission", 'export TEACHER_MISSION=example',
                     ' TEACHER_MISSION=example', 'TEACHER_MISSION=old\nTEACHER_MISSION=example']:
            with self.subTest(text=text):
                self.config.write_text(text + '\n')
                output = self.shell('''
worker_teacher_load_config
printf 'teacher:%s\n' "$TEACHER_MISSION"
worker_student_load_config
printf 'student:%s:%s\n' "$TEACHER_MISSION" "$STUDENT_RW_PATHS"
''').stdout
                self.assertEqual(output.splitlines(), ['teacher:example',
                    f'student:example:{self.root}/projects/example'])

    def test_idle_without_config_or_with_empty_mission_discards_inherited_selection(self):
        for text in [None, '', 'TEACHER_MISSION=', 'export TEACHER_MISSION=""']:
            with self.subTest(text=text):
                if text is None:
                    self.config.unlink()
                else:
                    self.config.write_text(text + '\n')
                self.shell('''
worker_teacher_load_config
[[ -z "${TEACHER_MISSION:-}" ]]
worker_student_load_config
[[ -z "${TEACHER_MISSION:-}" ]]
''', TEACHER_MISSION='inherited')

    def test_invalid_selection_and_missing_permission_file_fail_both_loaders(self):
        for value in ['../example', '..', '.', '/example', '"bad name"', '"example/other"',
                      '"example;other"', 'missing']:
            self.config.write_text(f'TEACHER_MISSION={value}\n')
            for loader in ['worker_teacher_load_config', 'worker_student_load_config']:
                with self.subTest(value=value, loader=loader):
                    result = self.shell(loader, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('[cortex]', result.stderr)

    def test_unreadable_config_paths_and_shell_errors_are_rejected(self):
        self.config.unlink()
        self.config.symlink_to(self.root / 'absent')
        for loader in ['worker_teacher_load_config', 'worker_student_load_config']:
            self.assertNotEqual(self.shell(loader, check=False).returncode, 0)
        self.config.unlink()
        self.config.write_text('return 1\n')
        for loader in ['worker_teacher_load_config', 'worker_student_load_config']:
            self.assertNotEqual(self.shell(loader, check=False).returncode, 0)

    def test_mission_change_or_removal_requires_restart(self):
        self.fence('other')
        for loader in ['worker_teacher_load_config', 'worker_student_load_config']:
            for replacement in ['TEACHER_MISSION=other', '']:
                with self.subTest(loader=loader, replacement=replacement):
                    self.config.write_text('TEACHER_MISSION=example\n')
                    result = self.shell(f'''
{loader}
printf '%s\n' "$REPLACEMENT" > "$CORTEX_DIR/agents/teacher/config.env"
{loader}
''', check=False, REPLACEMENT=replacement)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('restart both', result.stderr)

    def test_named_mission_cannot_fall_back_to_old_or_global_fence(self):
        self.config.write_text('TEACHER_MISSION=example\n')
        (self.root / 'agents/student/config.env').write_text('STUDENT_RW_PATHS=/old/global\n')
        (self.root / 'agents/student/missions/example.env').write_text('# no fence\n')
        result = self.shell('worker_student_load_config', check=False, STUDENT_RW_PATHS='/old/mission')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no STUDENT_RW_PATHS', result.stderr)

    def test_teacher_scope_rejects_direct_parent_and_symlinked_sensitive_paths(self):
        protected = ['scripts/start_agent.sh', 'config/cortex_defaults.sh', 'roles/worker.sh',
                     'agents/teacher/config.env', 'agents/student/config.env',
                     'agents/student/missions/example.env']
        targets = set(protected)
        targets.update(str(Path(p).parent) for p in protected)
        for number, path in enumerate(protected):
            alias = self.root / f'projects/example/alias_{number}'
            alias.symlink_to(self.root / path)
            targets.add(str(alias))
        for path in sorted(targets):
            with self.subTest(path=path):
                result = self.shell('worker_student_collect_round_scope "$BODY" teacher',
                    check=False, BODY=f'WRITABLE_PATHS:\n{path}\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('writable scope denied', result.stdout)
        self.shell('''
worker_student_collect_round_scope "$BODY" teacher
[[ "${STUDENT_ROUND_RW_PATHS[0]}" == "$CORTEX_DIR/projects/example" ]]
''', BODY='WRITABLE_PATHS:\nprojects/example\n')

    def test_standing_project_fence_still_works_and_teacher_cannot_widen_it(self):
        self.config.write_text('export TEACHER_MISSION="example"\n')
        self.shell('''
worker_student_collect_round_scope "$BODY" teacher
[[ ${#STUDENT_ROUND_RW_PATHS[@]} == 0 ]]
[[ "$STUDENT_RW_PATHS" == "$CORTEX_DIR/projects/example" ]]
''', BODY='WRITABLE_PATHS:\nscripts/start_agent.sh\n')

    def test_invalid_mission_prevents_registration_and_default_failure_propagates(self):
        self.config.write_text('TEACHER_MISSION=missing\n')
        self.assertNotEqual(self.shell('''
AGENT_DIR="$CORTEX_DIR/agents/teacher"
worker_teacher_prepare_registration
''', check=False).returncode, 0)
        self.assertFalse((self.root / 'agents/teacher/mission').exists())
        self.shell('''
source "$SOURCE_ROOT/roles/common.sh"
AGENT_ROLE=worker
worker_apply_defaults() { return 1; }
apply_model_tier() { echo 'must not apply'; }
if role_apply_defaults; then exit 1; fi
''')
        launcher = (ROOT / 'scripts/start_agent.sh').read_text()
        self.assertIn('role_apply_defaults || exit 2', launcher)
        self.assertIn('role_prepare_registration || exit 2', launcher)

    def test_successful_default_helper_preserves_overrides_and_empty_timeout(self):
        self.shell('''
AGENT_PROVIDER_EXPLICIT=1
WORKER_REVIEW_INTERVAL=77 WORKER_REVIEW_TIMEOUT=88
DEFAULT_WORKER_REVIEW_TIMEOUT_SECONDS=100
apply_model_tier() { :; }
worker_set_codex_defaults medium 3600 ''
worker_set_codex_defaults medium 3600 200
[[ "$WORKER_REVIEW_INTERVAL" == 77 && "$WORKER_REVIEW_TIMEOUT" == 88 ]]
''')

    @unittest.skipUnless(shutil.which('bwrap'), 'bubblewrap unavailable')
    def test_real_provider_launchers_reprotect_after_broad_writable_mounts(self):
        cli = self.root / 'bin/codex'
        cli.write_text('''#!/bin/bash
set -eu
python3 - <<'PROBE'
import os
from pathlib import Path
root = Path(os.environ['CORTEX_DIR'])
protected = ['scripts/start_agent.sh', 'config/cortex_defaults.sh', 'roles/worker.sh',
             'agents/teacher/config.env', 'agents/student/config.env',
             'agents/student/missions/example.env', 'external-config.env']
for name in protected:
    path = root/name
    path.read_text()
    try:
        path.write_text('forbidden')
    except OSError:
        pass
    else:
        raise SystemExit('protected file writable: ' + name)
(root/'projects/example/result.txt').write_text('project write works')
(root/'agents'/os.environ['AGENT_ID']/'result.txt').write_text('own state works')
(root/'agents'/('teacher' if os.environ['AGENT_ID']=='student' else 'student')/'inbox/message.msg').write_text('handoff works')
print('PASS: protected files readable, writes denied, project/state/inbox writes work')
PROBE
''')
        cli.chmod(0o755)
        (self.root / 'bin/claude').symlink_to('codex')
        # Protect both the config path and its resolved target after a broad RW bind.
        self.config.rename(self.root / 'external-config.env')
        self.config.symlink_to(self.root / 'external-config.env')
        for agent in ['student', 'teacher']:
            for provider in ['codex', 'claude']:
                with self.subTest(agent=agent, provider=provider):
                    self.shell('''
export PATH="$CORTEX_DIR/bin:$PATH"
AGENT_DIR="$CORTEX_DIR/agents/$AGENT_ID"
CORTEX_WORKER_BWRAP_RW="$CORTEX_DIR"
CODEX_MODEL=dummy CODEX_REASONING_EFFORT=medium CLAUDE_MODEL=dummy CLAUDE_EFFORT=medium
security_bwrap_ro_binds() {
    named_array_clear "$3"
    local path
    for path in /usr /bin /lib /lib64 /etc "$CORTEX_DIR"; do append_ro_bind_if_exists "$path" "$3"; done
}
security_claude_usage_stage_bind() { named_array_clear "$2"; }
worker_claude_pin_session() { :; }
prepare_codex_stage_home() { printf '%s' "$CORTEX_DIR/stage"; }
cleanup_codex_stage_home() { :; }
start_codex_stage_scrubber() { :; }
worker_append_ssh_binds() { named_array_clear "$1"; }
run_with_array_prefix() { shift; "$@"; }
timeout_cmd=()
if [[ "$PROVIDER" == codex ]]; then
    worker_launch_codex_generic probe "$CORTEX_DIR/working" "$CORTEX_DIR/out" "$CORTEX_DIR/last" timeout_cmd
else
    worker_launch_claude_generic probe "$CORTEX_DIR/working" "$CORTEX_DIR/out" timeout_cmd
fi
''', AGENT_ID=agent, PROVIDER=provider)


if __name__ == '__main__':
    unittest.main()
