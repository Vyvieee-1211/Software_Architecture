import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg

from loadtest import suite


def save_run(folder):
    folder.mkdir(parents=True)
    (folder / "metadata.json").write_text(json.dumps({
        "scenario": "S9", "workload": "flash", "db_pool_size": 5, "api_workers": 1, "users": 10,
        "steady_seconds": 2, "git_commit": "0123456789",
    }), encoding="utf-8")
    result_path = folder / "nfr_results.json"
    result_path.write_text(json.dumps({
        "scenario": "S9", "status": "FAIL", "http_requests": 4, "http_failures": 3, "failure_ratio": .75,
        "counters": {}, "inventory_ok": True,
        "metrics": {"POST /orders [POST flash]": {"count": 2, "p50_ms": 10, "p95_ms": 40, "p99_ms": 40}},
    }), encoding="utf-8")
    with (folder / "requests_local.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows([
            ["phase", "method", "status", "error"],
            ["setup", "GET", "200", ""],
            ["steady", "POST", "202", ""], ["steady", "POST", "503", "503"],
            ["steady", "INBOX", "0", "timeout"], ["steady", "WAITING", "0", "timeout"],
        ])
    return result_path


def test_report_only_uses_existing_runs_without_database(tmp_path, monkeypatch):
    folder = tmp_path / "full_dto_ramp_20261204"
    job = "S9_flash_p5_r1"
    result_path = save_run(folder / job / "S9_20261204_101112_1")
    progress = folder / "progress.json"
    progress.write_text(json.dumps({"jobs": [
        {"name": job, "status": "FAIL", "result_path": "\\".join(result_path.relative_to(folder).parts)},
        {"name": "S9_flash_p5_r2", "status": "PENDING"},
    ]}), encoding="utf-8")
    previous = result_path.read_bytes(), progress.read_bytes()
    report = tmp_path / "report.md"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["loadtest.suite", "--report-only", "--output", str(folder), "--report", str(report)])

    suite.main()

    markdown = report.read_text(encoding="utf-8")
    assert "**1/2 lượt**" in markdown
    assert "| S9 flash/5 | — | 1,00 | 50,00 | — | 40,00 | FAIL × 1 |" in markdown
    assert "## Phụ lục số đo theo endpoint" in markdown
    assert (result_path.read_bytes(), progress.read_bytes()) == previous


def test_suite_writes_dated_layout_and_report(tmp_path, monkeypatch):
    job = "S9_flash_p5_r1"
    monkeypatch.setattr(suite, "ROOT", tmp_path)
    monkeypatch.setattr(suite, "time", SimpleNamespace(strftime=lambda _: "20261204_101112", time=lambda: 0))
    monkeypatch.setattr(suite, "jobs", lambda: [(job, ["--workload", "flash", "--db-pool-size", "5"])])
    monkeypatch.setattr(sys, "argv", ["loadtest.suite"])
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://concert:concert@localhost/concert")
    monkeypatch.setattr(psycopg, "connect", MagicMock())

    def run(command, *, stdout, **kwargs):
        destination = Path(command[command.index("--output") + 1])
        save_run(destination / "S9_20261204_101112_1")
        stdout.write("Locust\n")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(suite.subprocess, "run", run)
    suite.main()

    folder = tmp_path / "loadtest" / "results" / "full_dto_ramp_20261204"
    report = tmp_path / "outputs" / "kiem-tai-20261204" / "Bao-cao-kiem-tai-tom-tat.md"
    state = json.loads((folder / "progress.json").read_text(encoding="utf-8"))
    assert state["status"] == "FINISHED"
    record, = state["jobs"]
    assert record["status"] == "FAIL"
    assert (folder / record["result_path"]).is_file()
    assert (folder / f"{job}.log").read_text(encoding="utf-8") == "Locust\n"
    assert record["result"]["http_requests"] == 2
    assert record["result"]["http_failures"] == 1
    assert report.is_file()
    with (folder / "scalability.csv").open(encoding="utf-8", newline="") as handle:
        row, = csv.DictReader(handle)
    assert float(row["http_rps"]) == 1
    assert float(row["error_ratio"]) == .5
    assert (folder / "scalability.svg").is_file()


def test_resume_recovers_saved_result_without_rerunning(tmp_path, monkeypatch):
    folder = tmp_path / "full_dto_ramp_20261204"
    job = "S9_flash_p5_r1"
    arguments = ["--workload", "flash", "--db-pool-size", "5"]
    completed = save_run(folder / job / "S9_20261204_100001_1")
    interrupted = folder / job / "S9_20261204_100002_1"
    interrupted.mkdir()
    (interrupted / "nfr_results.json").write_text('{"status":', encoding="utf-8")
    progress = folder / "progress.json"
    progress.write_text(json.dumps({"jobs": [{"name": job, "arguments": arguments, "status": "RUNNING"}]}), encoding="utf-8")
    report = tmp_path / "report.md"
    monkeypatch.setattr(suite, "jobs", lambda: [(job, arguments)])
    monkeypatch.setattr(sys, "argv", ["loadtest.suite", "--resume", "--output", str(folder), "--report", str(report)])
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://concert:concert@localhost/concert")
    connect = MagicMock(side_effect=AssertionError("Lượt đã lưu không cần khởi động DB."))
    monkeypatch.setattr(psycopg, "connect", connect)

    suite.main()

    connect.assert_not_called()
    state = json.loads(progress.read_text(encoding="utf-8"))
    assert state["status"] == "FINISHED"
    assert state["jobs"][0]["result_path"] == completed.relative_to(folder).as_posix()
    assert report.is_file()
