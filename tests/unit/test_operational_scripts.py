from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SERVICE = ROOT / "infrastructure" / "systemd" / "bh-dic.service.example"

REQUIRED_SCRIPTS = {
    "install.sh",
    "provision-bridge-host.sh",
    "update.sh",
    "init-config.sh",
    "doctor.sh",
    "browser-install.sh",
    "register-commands.sh",
    "run-foreground.sh",
    "start.sh",
    "stop.sh",
    "restart.sh",
    "status.sh",
    "healthcheck.sh",
    "logs.sh",
    "files.sh",
    "cleanup.sh",
    "backup.sh",
    "restore.sh",
    "audit-verify.sh",
    "run-tests.sh",
    "lint.sh",
    "security-check.sh",
}


def _read(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8")


def _git_bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    candidates = (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Git"
        / "usr"
        / "bin"
        / "bash.exe",
    )
    return next((str(path) for path in candidates if path.is_file()), None)


def test_required_operational_scripts_exist() -> None:
    assert REQUIRED_SCRIPTS <= {path.name for path in SCRIPTS.glob("*.sh")}


@pytest.mark.parametrize("script", sorted(REQUIRED_SCRIPTS | {"lib.sh"}))
def test_scripts_enforce_fail_closed_shell_baseline(script: str) -> None:
    text = _read(script)
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -Eeuo pipefail" in text
    assert "umask 077" in text
    assert "BASH_SOURCE[0]" in text
    assert not re.search(r"(?m)^\s*(?:source|\.)\s+[^\n]*\.env(?:\s|$)", text)
    assert not re.search(r"(?m)^\s*eval\s", text)
    assert "chmod 777" not in text
    assert "curl -k" not in text
    assert "--insecure" not in text


def test_lifecycle_scripts_guard_process_identity_and_force_kill() -> None:
    start = _read("start.sh")
    stop = _read("stop.sh")
    assert "doctor.sh" in start
    assert "flock -n" in start
    assert "nohup" in start
    assert "process_is_bh_dic" in start
    assert "kill -TERM" in stop
    assert "process_is_bh_dic" in stop
    assert "kill -KILL" in stop
    assert "--force" in stop
    assert stop.index('[[ "${force}" != "true" ]]') < stop.index('kill -KILL "${pid}"')


def test_update_is_non_root_fail_closed_and_keeps_systemd_and_pid_separate() -> None:
    library = _read("lib.sh")
    update = _read("update.sh")
    assert 'readonly SYSTEMD_SERVICE_UNIT="bh-dic.service"' in library
    assert "printf '%s\\n' \"${EUID}\"" in library
    assert "require_non_root_update_user" in update
    assert "systemctl show --no-pager" in library
    assert "--property=LoadState --property=ActiveState" in library
    assert "not-found:inactive" in library
    assert "loaded:inactive" in library
    assert update.count("require_systemd_safe_for_update") == 2
    first_systemd = update.index("require_systemd_safe_for_update")
    second_systemd = update.index("require_systemd_safe_for_update", first_systemd + 1)
    first_mutation = update.index('"${SCRIPT_DIR}/backup.sh"')
    assert first_systemd < update.index("project_tree_is_owned_and_readable")
    assert update.index("git status") < update.index('"${SCRIPT_DIR}/stop.sh"')
    assert update.index("git rev-list") < update.index('"${SCRIPT_DIR}/stop.sh"')
    assert update.index("git fetch") < update.index('"${SCRIPT_DIR}/stop.sh"')
    assert update.index('"${SCRIPT_DIR}/stop.sh"') < second_systemd < first_mutation
    assert "umask 022" not in update
    assert "chmod -R" not in update
    assert "systemctl stop" not in update
    assert "systemctl start" not in update


def test_cli_wrappers_match_the_implemented_cli() -> None:
    assert "run_cli health\n" in _read("healthcheck.sh")
    assert "health --json" not in _read("healthcheck.sh")
    assert "run_cli register-commands\n" in _read("register-commands.sh")
    assert "--guild-only" not in _read("register-commands.sh")
    cleanup = _read("cleanup.sh")
    assert "run_cli files list" in cleanup
    assert "run_cli files purge-expired" in cleanup
    assert "run_cli cleanup" not in cleanup


def test_env_reader_uses_portable_awk_quote_patterns() -> None:
    library = _read("lib.sh")
    assert '$0 ~ /^".*"$/' in library
    assert '$0 ~ /^\\".*\\"$/' not in library


def test_runtime_cache_is_confined_to_runtime_data() -> None:
    library = _read("lib.sh")

    assert '"${data_dir}/cache"' in library
    assert 'export XDG_CACHE_HOME="${data_dir}/cache"' in library


def test_doctor_checks_only_the_selected_model_endpoint_or_mtls_bridge() -> None:
    doctor = _read("doctor.sh")
    assert "from bh_dic.config import AppSettings" in doctor
    assert "OPENAI_RESPONSES_BASE_URL" in doctor
    assert "GROQ_OPENAI_BASE_URL" in doctor
    assert "settings.llama_base_url" in doctor
    assert 'settings.model_provider == "bridge"' in doctor
    assert 'provider_scheme = "mtls"' in doctor
    assert "model-check --live" in doctor
    assert "planner bridge mTLS endpoint and closed synthetic decision verified" in doctor
    assert "read_env_value LLAMA_BASE_URL" not in doctor
    assert 'runtime_config_valid}" != "true"' in doctor
    assert "--proto" in doctor
    assert "GROQ_API_KEY" not in doctor
    assert "OPENAI_API_KEY" not in doctor
    assert "ip -4 route show default" in doctor
    assert "ip -6 route show default" in doctor
    assert "restore the host's approved gateway" in doctor


def test_doctor_uses_only_a_runtime_local_playwright_browser_path() -> None:
    doctor = _read("doctor.sh")

    assert "read_env_value PLAYWRIGHT_BROWSERS_PATH" in doctor
    assert '"$(runtime_data_dir)"/*)' in doctor
    assert "PLAYWRIGHT_BROWSERS_PATH=${playwright_browsers_path}" in doctor
    assert "browser path must remain under the runtime data directory" in doctor


def test_doctor_never_contacts_a_non_sqlite_database() -> None:
    doctor = _read("doctor.sh")
    assert 'case "${database_url}" in' in doctor
    assert "sqlite+aiosqlite:///*)" in doctor
    assert "doctor performs no database network I/O" in doctor


def test_backup_excludes_secrets_sessions_and_uploads_by_default() -> None:
    backup = _read("backup.sh")
    assert 'environment_file_included": False' in backup
    assert 'browser_session_included": False' in backup
    assert 'uploads_included": False' in backup
    assert '"${PROJECT_ROOT}/.env"' not in backup
    assert '"${data_dir}/session"' not in backup
    assert '"${data_dir}/uploads"' not in backup
    assert "source.backup(target)" in backup
    assert "sha256sum" in backup


def test_restore_requires_confirmation_and_rejects_unsafe_archives() -> None:
    restore = _read("restore.sh")
    assert '"${confirmation}" == "RESTORE"' in restore
    assert "require_bot_stopped" in restore
    assert '".." in path.parts' in restore
    assert "links and special archive members are forbidden" in restore
    assert "sha256sum --check --strict" in restore
    assert "mandatory pre-restore backup" in restore


def test_systemd_example_is_hardened_and_not_self_enabling() -> None:
    text = SERVICE.read_text(encoding="utf-8")
    expected = (
        "User=bh-dic",
        "Group=bh-dic",
        "ConditionPathExists=/opt/bh-dic/.env",
        "EnvironmentFile=/opt/bh-dic/.env",
        "ExecCondition=/usr/bin/test -f /opt/bh-dic/.env",
        "ExecStartPre=/opt/bh-dic/scripts/doctor.sh --quiet",
        "ExecStart=/opt/bh-dic/scripts/run-foreground.sh",
        "RestartPreventExitStatus=78",
        "UMask=0077",
        "NoNewPrivileges=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "CapabilityBoundingSet=",
        "ReadWritePaths=/opt/bh-dic/var",
    )
    assert all(setting in text for setting in expected)
    assert "ConditionPathIsRegularFile=" not in text
    assert "systemctl enable" not in text
    assert "systemctl start" not in text


def test_bridge_host_provisioning_is_exact_and_never_starts_services() -> None:
    script = _read("provision-bridge-host.sh")

    assert '[[ "$(effective_user_id)" == "0" ]]' in script
    assert "--expected-commit must be a full SHA" in script
    assert "source checkout must be clean" in script
    assert "rev-parse --is-inside-work-tree" in script
    assert 'readonly INSTALL_ROOT="/opt/bh-dic-bridge"' in script
    assert 'readonly CONFIG_ROOT="/etc/bh-dic-bridge"' in script
    assert 'readonly STATE_ROOT="/var/lib/bh-dic-bridge"' in script
    assert "systemctl daemon-reload" in script
    assert "systemctl enable" not in script
    assert "systemctl start" not in script
    assert "systemctl restart" not in script
    assert "codex_cli_bin import bundled_codex_path" in script
    assert 'chmod 0755 -- "${codex_runtime}"' in script


def test_all_bash_scripts_parse() -> None:
    bash = _git_bash()
    if bash is None:
        pytest.skip("Bash is not installed")
    for script in sorted(SCRIPTS.glob("*.sh")):
        completed = subprocess.run(  # noqa: S603 - executable and inputs are trusted repo paths
            [bash, "-n", str(script)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert completed.returncode == 0, f"{script.name}: {completed.stderr}"
