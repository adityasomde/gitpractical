#!/usr/bin/env python3
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from flask import Flask, jsonify, render_template, request


APP_ROOT = Path(__file__).resolve().parent
REPO_ROOT = APP_ROOT.parent
PUSH_SCRIPT = REPO_ROOT / "push_to_github.py"
HISTORY_SCRIPT = REPO_ROOT / "git_history_generator.py"


@dataclass(frozen=True)
class SourceRepo:
    key: str
    label: str
    path: Path
    default_repo_name: str


SOURCE_REPOS = {
    repo.key: repo
    for repo in (
        SourceRepo(
            key="gitpractical",
            label="gitpractical",
            path=Path("/srv/gitpractical"),
            default_repo_name="gitpractical",
        ),
        SourceRepo(
            key="super300",
            label="super300",
            path=Path("/srv/super300"),
            default_repo_name="super300",
        ),
    )
}

DEFAULT_START_DATE = "2026-01-01"
DEFAULT_END_DATE = "2026-03-31"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

JOB_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
HISTORY_PROGRESS_RE = re.compile(r"PORTAL_HISTORY_PROGRESS:(\d+)/(\d+)")
PUSH_WRITING_RE = re.compile(r"Writing objects:\s+(\d+)%")
PUSH_COUNTING_RE = re.compile(r"Counting objects:\s+(\d+)%")


def run_command(args: list[str], cwd: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        args,
        cwd=cwd,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def set_job(job_id: str, **updates: object) -> None:
    with JOB_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(updates)


def append_log(job_id: str, message: str) -> None:
    with JOB_LOCK:
        if job_id in JOBS:
            JOBS[job_id]["log"] += message


def append_log_line(job_id: str, line: str) -> None:
    append_log(job_id, line if line.endswith("\n") else f"{line}\n")


def ensure_git_repo(workdir: Path) -> str:
    run_command(["git", "init"], workdir)
    run_command(["git", "config", "user.email", "dev@example.com"], workdir)
    run_command(["git", "config", "user.name", "Developer"], workdir)
    run_command(["git", "add", "."], workdir)
    status = run_command(["git", "status", "--porcelain"], workdir)
    if not status.stdout.strip():
        return "Workspace already had nothing new to commit.\n"

    commit_env = {
        "GIT_AUTHOR_DATE": f"{DEFAULT_START_DATE}T09:00:00",
        "GIT_COMMITTER_DATE": f"{DEFAULT_START_DATE}T09:00:00",
    }
    result = run_command(
        ["git", "commit", "-m", "Initial commit: Project import"],
        workdir,
        extra_env=commit_env,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout or "Initial git commit failed.")
    return "Created a single initial git commit.\n"


def copy_source_repo(source: SourceRepo) -> Path:
    if not source.path.exists():
        raise FileNotFoundError(f"Source directory not found: {source.path}")

    temp_root = Path(tempfile.mkdtemp(prefix=f"{source.key}-push-"))
    workspace = temp_root / source.key
    shutil.copytree(
        source.path,
        workspace,
        dirs_exist_ok=True,
        symlinks=True,
        ignore_dangling_symlinks=True,
    )
    return workspace


def stream_history(job_id: str, workspace: Path, start_date: str, end_date: str) -> None:
    process = subprocess.Popen(
        [
            "python3",
            str(HISTORY_SCRIPT),
            "-d",
            str(workspace),
            "-s",
            start_date,
            "-e",
            end_date,
        ],
        cwd=REPO_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        bufsize=1,
    )
    assert process.stdout is not None
    for raw_line in process.stdout:
        line = raw_line.rstrip("\n")
        match = HISTORY_PROGRESS_RE.search(line)
        if match:
            done = int(match.group(1))
            total = max(int(match.group(2)), 1)
            history_percent = int(done * 100 / total)
            set_job(
                job_id,
                percent=min(20 + int(history_percent * 0.4), 60),
                stage=f"Generating git history: {done}/{total} commits",
                history_percent=history_percent,
            )
            continue
        if line.startswith("PORTAL_HISTORY_TOTAL:"):
            continue
        append_log_line(job_id, line)
    if process.wait() != 0:
        raise RuntimeError("Git history generation failed.")


def stream_push(job_id: str, workspace: Path, username: str, token: str, repo_name: str, private: bool) -> None:
    args = [
        "python3",
        str(PUSH_SCRIPT),
        "--token",
        token,
        "--directory",
        str(workspace),
        "--allow-existing",
        "--no-remote-config",
        "--allow-dirty",
    ]
    if private:
        args.append("--private")
    args.extend([username, repo_name])

    process = subprocess.Popen(
        args,
        cwd=REPO_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        bufsize=1,
    )
    assert process.stdout is not None
    current_phase = "Starting GitHub push"
    for raw_line in process.stdout:
        line = raw_line.rstrip("\n")
        if line.startswith("PORTAL_PUSH_PHASE:"):
            phase = line.split(":", 1)[1].strip()
            current_phase = "Pushing repository" if phase == "main" else "Pushing tags"
            set_job(job_id, stage=current_phase)
            continue
        match = PUSH_WRITING_RE.search(line) or PUSH_COUNTING_RE.search(line)
        if match:
            push_percent = int(match.group(1))
            set_job(
                job_id,
                percent=min(65 + int(push_percent * 0.3), 95),
                stage=f"{current_phase}: {push_percent}%",
                push_percent=push_percent,
            )
        append_log_line(job_id, line)
    if process.wait() != 0:
        raise RuntimeError("GitHub push failed.")


def run_job(job_id: str, payload: dict[str, str | bool]) -> None:
    workspace: Path | None = None
    try:
        source = SOURCE_REPOS[payload["source_repo"]]

        set_job(job_id, percent=8, stage="Copying source repo to a temporary workspace")
        workspace = copy_source_repo(source)
        append_log(job_id, f"Prepared workspace from {source.path}.\n")

        if payload["generate_history"]:
            set_job(job_id, percent=20, stage="Generating git history", history_percent=0)
            stream_history(job_id, workspace, payload["start_date"], payload["end_date"])
        else:
            set_job(job_id, percent=45, stage="Creating initial git commit", history_percent=100)
            append_log(job_id, ensure_git_repo(workspace))

        set_job(job_id, percent=65, stage="Starting GitHub push", push_percent=0)
        stream_push(
            job_id,
            workspace,
            payload["github_username"],
            payload["github_token"],
            payload["target_repo_name"],
            bool(payload["private_repo"]),
        )
        set_job(job_id, percent=100, stage="Completed", status="done", history_percent=100, push_percent=100)
    except Exception as exc:
        set_job(job_id, status="error", stage="Failed")
        append_log(job_id, f"\n{exc}")
    finally:
        if workspace is not None:
            shutil.rmtree(workspace.parent, ignore_errors=True)


def build_form_data() -> dict[str, str]:
    return {
        "source_repo": "gitpractical",
        "github_username": "",
        "github_token": "",
        "target_repo_name": "gitpractical",
        "private_repo": "on",
        "generate_history": "",
        "start_date": DEFAULT_START_DATE,
        "end_date": DEFAULT_END_DATE,
    }


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        repos=SOURCE_REPOS.values(),
        form_data=build_form_data(),
    )


@app.post("/start")
def start_job():
    form_data = {
        "source_repo": request.form.get("source_repo", "gitpractical").strip(),
        "github_username": request.form.get("github_username", "").strip(),
        "github_token": request.form.get("github_token", "").strip(),
        "target_repo_name": request.form.get("target_repo_name", "").strip(),
        "private_repo": bool(request.form.get("private_repo", "")),
        "generate_history": bool(request.form.get("generate_history", "")),
        "start_date": request.form.get("start_date", DEFAULT_START_DATE).strip(),
        "end_date": request.form.get("end_date", DEFAULT_END_DATE).strip(),
    }

    if form_data["source_repo"] not in SOURCE_REPOS:
        return jsonify({"ok": False, "error": "Invalid source repo selected."}), 400
    if not form_data["github_username"]:
        return jsonify({"ok": False, "error": "GitHub username is required."}), 400
    if not form_data["github_token"]:
        return jsonify({"ok": False, "error": "GitHub token is required."}), 400
    if not form_data["target_repo_name"]:
        return jsonify({"ok": False, "error": "Target repo name is required."}), 400

    job_id = uuid.uuid4().hex
    with JOB_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "percent": 2,
            "stage": "Queued",
            "log": "",
            "history_percent": 0,
            "push_percent": 0,
        }

    thread = threading.Thread(target=run_job, args=(job_id, form_data), daemon=True)
    thread.start()
    return jsonify({"ok": True, "job_id": job_id})


@app.get("/status/<job_id>")
def job_status(job_id: str):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "Job not found."}), 404
        return jsonify({"ok": True, **job})


@app.get("/repos")
def repo_options():
    return jsonify(
        {
            "ok": True,
            "repos": [asdict(repo) for repo in SOURCE_REPOS.values()],
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8090")))
