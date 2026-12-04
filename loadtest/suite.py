"""Chạy tuần tự S0–S10, giữ kết quả từng lượt và tiếp tục khi một lượt FAIL."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from loadtest.reporting import REPORT_NAME, read_json, request_counts, summarize_result, write_report
from loadtest.run import ROOT
from loadtest.scalability import write_scalability


RESULT_PREFIX = "full_dto_ramp_"


def jobs():
    for index in range(0, 9):
        for repeat in range(1, 4):
            yield f"S{index}_r{repeat}", ["--db-pool-size", "20"]
    for pool in (5, 10, 20):
        for workload in ("flash", "funnel"):
            for repeat in range(1, 4):
                yield f"S9_{workload}_p{pool}_r{repeat}", [
                    "--workload", workload, "--db-pool-size", str(pool)]
    for repeat in range(1, 4):
        yield f"S10_r{repeat}", ["--db-pool-size", "20", "--inject-db-outage"]


def write_state(folder, state):
    temporary = folder / "progress.tmp"
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(folder / "progress.json")
    lines = ["# Kết quả chạy S0–S10", "", "Mỗi cấu hình chạy ba lượt; API, Locust và DB cùng máy.",
             "Một API worker, pool 20 + 10. S9 thử pool 5, 10 và 20 cho hai workload, mỗi cấu hình ba lượt.",
             "Mỗi lượt dùng DB mới và seed riêng.",
             "", "| Kịch bản | Trạng thái | HTTP requests | HTTP lỗi | Kho |", "|---|---|---:|---:|---|"]
    for job in state["jobs"]:
        result = job.get("result", {})
        lines.append(f"| {job['name']} | {job['status']} | {result.get('http_requests', '')} | "
                     f"{result.get('http_failures', '')} | {result.get('inventory_ok', '')} |")
    lines += ["", "INCONCLUSIVE nghĩa là thiếu bằng chứng để kết luận đạt đầy đủ tiêu chí.",
              "Chi tiết từng lượt nằm trong các thư mục cùng tên kịch bản."]
    (folder / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    write_scalability(folder, state)


def record_result(folder, job):
    for result_path in sorted((folder / job["name"]).glob("*/nfr_results.json"), reverse=True):
        try:
            result = read_json(result_path)
        except json.JSONDecodeError:
            # Lượt bị ngắt có thể dừng giữa chừng khi đang ghi JSON.
            continue
        if "status" in result:
            job.update(status=result["status"], result_path=result_path.relative_to(folder).as_posix(),
                       result=summarize_result(result, request_counts(result_path.parent)))
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Thư mục log, mặc định loadtest/results/full_dto_ramp_YYYYMMDD")
    parser.add_argument("--report", type=Path, help="Đường dẫn báo cáo Markdown tổng hợp")
    parser.add_argument("--locust-workers", type=int, default=4)
    parser.add_argument("--api-port", type=int, default=8004)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true", help="Tiếp tục các lượt chưa có kết quả")
    mode.add_argument("--report-only", action="store_true", help="Đọc kết quả đã lưu để viết báo cáo")
    args = parser.parse_args()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    folder = args.output or ROOT / "loadtest" / "results" / f"{RESULT_PREFIX}{stamp[:8]}"
    if not args.output and not (args.resume or args.report_only) and folder.exists():
        folder = folder.with_name(f"{RESULT_PREFIX}{stamp}")
    folder = folder.resolve()
    report = args.report or ROOT / "outputs" / f"kiem-tai-{folder.name.removeprefix(RESULT_PREFIX)}" / REPORT_NAME
    report = report.resolve()
    if args.resume or args.report_only:
        state = read_json(folder / "progress.json")
        if not state:
            parser.error(f"Không tìm thấy progress.json trong {folder}")
    if args.report_only:
        write_report(folder, state, report)
        print(f"Báo cáo tổng hợp đã lưu tại {report}")
        return

    import psycopg
    from psycopg import sql
    from sqlalchemy.engine import make_url

    plan = list(jobs())
    database_url = os.environ["DATABASE_URL"]
    base_url = database_url.replace("postgresql+psycopg://", "postgresql://")
    if args.resume:
        if [(job["name"], job["arguments"]) for job in state["jobs"]] != plan:
            parser.error("Thư mục này dùng kế hoạch cũ. Hãy chọn thư mục mới cho bộ chạy một API worker.")
        state["status"] = "RUNNING"
    else:
        folder.mkdir(parents=True)
        state = {"started_at": time.time(), "status": "RUNNING", "jobs": [
            {"name": name, "arguments": extra, "status": "PENDING"} for name, extra in plan]}
    write_state(folder, state)
    for index, job in enumerate(state["jobs"], 1):
        if job["status"] not in {"PENDING", "RUNNING"}:
            continue
        if job["status"] == "RUNNING" and record_result(folder, job):
            job["finished_at"] = time.time()
            write_state(folder, state)
            continue
        if (folder / "stop-after-current").exists():
            state["status"] = "STOPPED"
            break
        database = f"loadtest_{stamp}_{index:02d}"
        job.update(status="RUNNING", started_at=time.time(), database=database)
        state["current"] = job["name"]
        write_state(folder, state)
        print(f"START {index}/{len(state['jobs'])}: {job['name']}", flush=True)
        try:
            # Mỗi lượt một DB mới: yêu cầu pending và sweeper từ lượt trước không ảnh hưởng lượt sau.
            with psycopg.connect(base_url, autocommit=True, connect_timeout=10) as conn:
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            # Runner dùng URL SQLAlchemy; thông tin tài khoản không được ghi vào manifest.
            url = make_url(database_url).set(database=database).render_as_string(hide_password=False)
            env = dict(os.environ, DATABASE_URL=url, LOADTEST_DATABASE_URL=url,
                       PAYMENT_WEBHOOK_SECRET="dev-payment-secret-change-me", PYTHONIOENCODING="utf-8",
                       SETUP_TIMEOUT_SECONDS="1800", DB_MAX_OVERFLOW="10", DB_POOL_TIMEOUT_SECONDS="2")
            scenario = job["name"].split("_")[0]
            locust_workers = 1 if scenario == "S0" else args.locust_workers
            command = [sys.executable, "-m", "loadtest.run", scenario, "--start-api", "--prepare",
                       "--api-port", str(args.api_port), "--host", f"http://127.0.0.1:{args.api_port}",
                       "--locust-workers", str(locust_workers), "--output", str(folder / job["name"])] + job["arguments"]
            with (folder / f"{job['name']}.log").open("a", encoding="utf-8") as log:
                completed = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            job["exit_code"] = completed.returncode
            if not record_result(folder, job):
                job["status"] = "ERROR"
                job["error"] = "Không có nfr_results.json; xem log của lượt chạy."
        except Exception as exc:
            job["status"] = "ERROR"
            job["error"] = type(exc).__name__
        job["finished_at"] = time.time()
        write_state(folder, state)
        print(f"END {job['name']}: {job['status']}", flush=True)
    else:
        state["status"] = "FINISHED"
    state["finished_at"] = time.time()
    state.pop("current", None)
    write_state(folder, state)
    write_report(folder, state, report)
    print(f"Báo cáo tổng hợp đã lưu tại {report}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
