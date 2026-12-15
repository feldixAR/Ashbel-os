"""Lean, credential-free verification entry point; existing CI owns the full gate."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
# Do not inherit production DB URLs, provider keys, tokens or ambient dotenv.
SAFE_ENV = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMP", "TEMP",
            "TMPDIR", "LANG", "LC_ALL", "VIRTUAL_ENV", "PYTHONUTF8")


def isolated_env(root=ROOT):
    if any((root / name).exists() for name in (".env", ".env.local")):
        raise ValueError("Use a clean test checkout without .env/.env.local.")
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env.update(
        ENVIRONMENT="test", ENV="test", DATABASE_URL="sqlite:///:memory:",
        PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1",
        PYTHON_DOTENV_DISABLED="1", ASHBEL_SOURCE_CONTEXT_ENABLED="false",
        ASHBEL_BUSINESS_EVENTS_ENABLED="false",
        ASHBEL_AI_SPECIALISTS_ENABLED="false", ASHBEL_CALENDAR_SYNC_ENABLED="false",
        TELEGRAM_OWNER_CHAT_ENABLED="false",
    )
    return env


def run_stage(name, command, env, root=ROOT, timeout=840):
    print(f"=== {name} ===", flush=True)
    try:
        result = subprocess.run(command, cwd=root, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"BLOCKED {name}: {exc}", file=sys.stderr)
        return 1
    print(f"{name}: {'PASS' if result.returncode == 0 else 'FAIL'}", flush=True)
    return result.returncode


def check_syntax(root, env):
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "*.py"], cwd=root, env=env,
        timeout=30,
    ).split(b"\0")
    count = 0
    for raw_path in paths:
        if not raw_path:
            continue
        path = root / os.fsdecode(raw_path)
        if not path.exists():  # Deleted tracked files are not part of candidate.
            continue
        compile(path.read_bytes(), str(path.relative_to(root)), "exec")
        count += 1
    if not count:
        raise ValueError("No tracked Python files; verification requires the repository.")
    print(f"Syntax: PASS ({count} tracked Python files)", flush=True)


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("quick", "full"))
    parser.add_argument("targets", nargs="*")
    parser.add_argument("--junitxml")
    args = parser.parse_args(argv)
    if args.mode == "quick" and (
        not args.targets or any(not x.startswith("tests/") for x in args.targets)
    ):
        parser.error("quick requires explicit tests/ paths or pytest node IDs")
    if args.mode == "full" and args.targets:
        parser.error("full always runs the complete tests/ suite")
    try:
        env = isolated_env(root)
        if args.mode == "full":
            check_syntax(root, env)
            status = run_stage("Dependency consistency", [sys.executable, "-m", "pip", "check"], env, root, 90)
            if status:
                return status
        command = [sys.executable, "-m", "pytest", "-q", "--tb=short"]
        if args.junitxml:
            command.append("--junitxml=" + args.junitxml)
        command.extend(args.targets if args.mode == "quick" else ["tests/"])
        status = run_stage("Targeted tests" if args.mode == "quick" else "Isolated regression/runtime suite", command, env, root)
        if not status and args.mode == "full":
            print("Isolated checks passed; PostgreSQL CI and live/UI acceptance remain separate where required.")
        return status
    except (ValueError, OSError, SyntaxError, subprocess.SubprocessError) as exc:
        print(f"BLOCKED verification: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
