"""Unit tests for scripts/deploy_hostinger.sh using isolated fake ssh/docker binaries."""
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "deploy_hostinger.sh"


def _setup_sandbox(
    tmp_path: Path,
    *,
    running: bool = False,
    fail_build: bool = False,
    fail_up: bool = False,
    fail_rollback_build: bool = False,
):
    opt_apps = tmp_path / "opt" / "apps"
    app_dir = opt_apps / "src" / "ares"
    app_dir.mkdir(parents=True)
    (app_dir / "sentinel.txt").write_text("OLD_GOOD", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ssh_log = tmp_path / "ssh_calls.log"
    docker_log = tmp_path / "docker_calls.log"
    key_meta = tmp_path / "key_meta.log"

    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
key_path=""
known_hosts_path=""
args=("$@")
i=0
while [ "$i" -lt "${{#args[@]}}" ]; do
  case "${{args[$i]}}" in
    -i)
      i=$((i + 1))
      key_path="${{args[$i]}}"
      ;;
    -o)
      i=$((i + 1))
      if [[ "${{args[$i]}}" == UserKnownHostsFile=* ]]; then
        known_hosts_path="${{args[$i]#UserKnownHostsFile=}}"
      fi
      ;;
  esac
  i=$((i + 1))
done
remote_cmd="${{args[$(( ${{#args[@]}} - 1 ))]}}"
printf 'ARGS=%s\\n' "${{args[*]}}" >> "{ssh_log}"
if [ -n "$key_path" ]; then
  printf 'KEY_PATH=%s\\n' "$key_path" >> "{key_meta}"
  printf 'KEY_MODE=%s\\n' "$(python3 -c 'import os,stat,sys; print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode)))' "$key_path")" >> "{key_meta}"
fi
if [ -n "$known_hosts_path" ]; then
  printf 'KNOWN_HOSTS_PATH=%s\\n' "$known_hosts_path" >> "{key_meta}"
fi
rewritten="${{remote_cmd//\\/opt\\/apps/{opt_apps}}}"
if [ "$rewritten" = "bash -s" ]; then
  script_content="$(cat)"
  script_content="${{script_content//\\/opt\\/apps/{opt_apps}}}"
  exec bash -c "$script_content"
else
  exec bash -c "$rewritten"
fi
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    build_count_file = tmp_path / "build_count.txt"
    up_count_file = tmp_path / "up_count.txt"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{docker_log}"
if [ "${{1:-}}" = "inspect" ]; then
  echo "{'true' if running else 'false'}"
  exit 0
fi
if [ "${{1:-}}" = "compose" ] && [ "${{2:-}}" = "build" ]; then
  count=0
  if [ -f "{build_count_file}" ]; then
    count="$(cat "{build_count_file}")"
  fi
  count=$((count + 1))
  echo "$count" > "{build_count_file}"
  if [ "{'true' if fail_build else 'false'}" = "true" ] && [ "$count" -eq 1 ]; then
    exit 1
  fi
  if [ "{'true' if fail_rollback_build else 'false'}" = "true" ] && [ "$count" -ge 2 ]; then
    exit 1
  fi
  exit 0
fi
if [ "${{1:-}}" = "compose" ] && [ "${{2:-}}" = "up" ]; then
  count=0
  if [ -f "{up_count_file}" ]; then
    count="$(cat "{up_count_file}")"
  fi
  count=$((count + 1))
  echo "$count" > "{up_count_file}"
  if [ "{'true' if fail_up else 'false'}" = "true" ] && [ "$count" -eq 1 ]; then
    exit 1
  fi
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(fake_home),
        "RUNNER_TEMP": str(runner_temp),
        "VPS_HOST": "203.0.113.10",
        "VPS_USER": "deploy",
        "VPS_SSH_KEY": "FAKE-SSH-KEY-FOR-TEST",
        "VPS_HOST_KEY": "203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST",
    }
    return {
        "env": env,
        "app_dir": app_dir,
        "prev_dir": opt_apps / "src" / "ares.prev",
        "next_dir": opt_apps / "src" / "ares.next",
        "runner_temp": runner_temp,
        "fake_home": fake_home,
        "ssh_log": ssh_log,
        "docker_log": docker_log,
        "key_meta": key_meta,
    }


def _run_deploy(env):
    return subprocess.run(
        ["bash", str(SCRIPT_PATH)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def test_upload_uses_isolated_temp_files_and_cleans_up(tmp_path):
    sb = _setup_sandbox(tmp_path, running=False, fail_build=False)

    res = _run_deploy(sb["env"])

    assert res.returncode == 0, res.stderr
    meta = sb["key_meta"].read_text(encoding="utf-8")
    assert "KEY_MODE=0o600" in meta
    assert "KNOWN_HOSTS_PATH=" in meta
    assert not (sb["fake_home"] / ".ssh" / "known_hosts").exists()
    assert list(sb["runner_temp"].iterdir()) == []
    assert (sb["app_dir"] / "scripts" / "deploy_hostinger.sh").is_file()


def test_stopped_container_builds_without_waking(tmp_path):
    sb = _setup_sandbox(tmp_path, running=False, fail_build=False)

    res = _run_deploy(sb["env"])

    assert res.returncode == 0, res.stderr
    docker_calls = sb["docker_log"].read_text(encoding="utf-8")
    assert "compose build ares-xzy-gq" in docker_calls
    assert "compose up -d" not in docker_calls
    assert not sb["prev_dir"].exists()
    assert not sb["next_dir"].exists()


def test_running_container_builds_and_restarts(tmp_path):
    sb = _setup_sandbox(tmp_path, running=True, fail_build=False)

    res = _run_deploy(sb["env"])

    assert res.returncode == 0, res.stderr
    docker_calls = sb["docker_log"].read_text(encoding="utf-8")
    assert "compose build ares-xzy-gq" in docker_calls
    assert "compose up -d ares-xzy-gq" in docker_calls
    assert not sb["prev_dir"].exists()


def test_failed_build_rolls_back_and_exits_nonzero(tmp_path):
    sb = _setup_sandbox(tmp_path, running=False, fail_build=True)

    res = _run_deploy(sb["env"])

    assert res.returncode != 0
    assert (sb["app_dir"] / "sentinel.txt").read_text(encoding="utf-8") == "OLD_GOOD"
    assert not sb["prev_dir"].exists()
    docker_calls = sb["docker_log"].read_text(encoding="utf-8")
    assert "compose up -d" not in docker_calls


def test_failed_restart_rebuilds_and_restarts_previous(tmp_path):
    sb = _setup_sandbox(tmp_path, running=True, fail_up=True)

    res = _run_deploy(sb["env"])

    assert res.returncode != 0
    assert (sb["app_dir"] / "sentinel.txt").read_text(encoding="utf-8") == "OLD_GOOD"
    docker_calls = sb["docker_log"].read_text(encoding="utf-8").splitlines()
    assert docker_calls.count("compose build ares-xzy-gq") == 2
    assert docker_calls.count("compose up -d ares-xzy-gq") == 2


def test_failed_rollback_rebuild_skips_restart(tmp_path):
    sb = _setup_sandbox(tmp_path, running=True, fail_up=True, fail_rollback_build=True)

    res = _run_deploy(sb["env"])

    assert res.returncode != 0
    assert (sb["app_dir"] / "sentinel.txt").read_text(encoding="utf-8") == "OLD_GOOD"
    docker_calls = sb["docker_log"].read_text(encoding="utf-8").splitlines()
    assert docker_calls.count("compose build ares-xzy-gq") == 2
    assert docker_calls.count("compose up -d ares-xzy-gq") == 1
