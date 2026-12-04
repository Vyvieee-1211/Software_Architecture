"""Tổng hợp báo cáo Markdown từ bằng chứng đã lưu của một đợt kiểm tải."""

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from tempfile import NamedTemporaryFile

from loadtest.assessment import rows


HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
REPORT_NAME = "Bao-cao-kiem-tai-tom-tat.md"
SCENARIOS = {
    "S0": "Giữ vé, thanh toán mock, cấp QR và hủy hoàn tiền.",
    "S1": "Đọc concert và hạng vé.",
    "S2": "Gửi yêu cầu giữ đồng loạt vào hạng 500 vé.",
    "S3": "Xem, giữ vé và thanh toán mock, có đơn bỏ dở.",
    "S4": "Giữ vé rồi đo thời gian hồi kho sau khi hết hạn.",
    "S5": "Gửi song song ba yêu cầu cùng khóa idempotency.",
    "S6": "Tranh chấp hủy, hoàn tiền và thanh toán sát hạn giữ.",
    "S7": "Gửi năm webhook giống nhau cho mỗi giao dịch.",
    "S8": "So sánh độ trễ, RAM và kết nối DB giữa 5 phút đầu và cuối.",
    "S9": "So sánh các kích thước pool ở tải mở bán và phễu mua vé.",
    "S10": "Đo phản hồi khi PostgreSQL bị gián đoạn và khi phục hồi.",
}
ERROR_COLUMNS = {
    "503": "503", "other_5xx": "5xx khác", "refused": "Từ chối kết nối",
    "timeout": "Timeout", "no_response": "Mất phản hồi còn lại", "other": "Lỗi khác",
    "business": "400/409 nghiệp vụ được chấp nhận",
}
RESOURCE_COLUMNS = {
    "api_cpu": "CPU API (%)", "api_ram": "RAM API (MiB)", "db_cpu": "CPU DB (%)", "db_ram": "RAM DB (MiB)",
    "connections": "Kết nối PG", "waiting_locks": "Chờ khóa PG", "deadlocks": "Deadlock PG", "pool_timeouts": "Pool timeout",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def saved_result_path(folder, job):
    return folder / job["result_path"].replace("\\", "/")


def request_counts(folder):
    paths = sorted(folder.glob("requests_*.csv"))
    if not paths:
        return None
    counts = Counter()
    for path in paths:
        for row in rows(path):
            if row["phase"] != "steady" or row["method"] not in HTTP_METHODS:
                continue
            counts["requests"] += 1
            status, error = row["status"], row["error"].lower()
            if not error:
                counts["business"] += status in {"400", "409"}
                continue
            counts["failures"] += 1
            if status == "503":
                counts["503"] += 1
            elif status.startswith("5"):
                counts["other_5xx"] += 1
            elif "connectionrefused" in error or "winerror 10061" in error:
                counts["refused"] += 1
            elif "timeout" in error or "timed out" in error:
                counts["timeout"] += 1
            elif status == "0":
                counts["no_response"] += 1
            else:
                counts["other"] += 1
    return counts


def summarize_result(result, counts):
    summary = {key: result.get(key) for key in (
        "status", "http_requests", "http_failures", "failure_ratio", "counters", "inventory_ok",
    )}
    if counts is not None:
        summary.update(http_requests=counts["requests"], http_failures=counts["failures"],
                       failure_ratio=counts["failures"] / max(1, counts["requests"]))
    return summary


def memory_mib(value):
    match = re.match(r"([\d.]+)\s*(\w+)", value)
    units = {"B": 1, "kB": 1000, "MB": 1000**2, "GB": 1000**3,
             "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
    if match and match[2] in units:
        return float(match[1]) * units[match[2]] / 1024**2
    return None


def resource_stats(folder, metadata):
    samples = defaultdict(list)
    start = read_json(folder / "steady_start.json").get("timestamp")
    duration = metadata.get("steady_seconds", 0)
    for row in rows(folder / "resources.csv"):
        if row["phase"] != "steady":
            continue
        rss = float(row.get("api_rss_bytes") or 0) / 1024**2
        if rss:
            samples["api_ram"].append(rss)
            samples["api_cpu"].append(float(row["api_cpu_percent"]))
            if start is not None and metadata.get("scenario") == "S8":
                elapsed = float(row["timestamp"]) - start
                if elapsed <= 300:
                    samples["first_rss"].append(rss)
                if elapsed >= duration - 300:
                    samples["last_rss"].append(rss)
        for container in json.loads(row.get("docker_stats_json") or "[]"):
            name, db_name = container.get("Name", ""), metadata.get("db_container")
            if (db_name and db_name == name) or (not db_name and "-db-" in name):
                samples["db_cpu"].append(float(container["CPUPerc"].rstrip("%")))
                memory = memory_mib(container["MemUsage"])
                if memory is not None:
                    samples["db_ram"].append(memory)
    for row in rows(folder / "pg_activity.csv"):
        if row["phase"] == "steady" and not row.get("error"):
            for key in ("connections", "waiting_locks", "deadlocks"):
                if row.get(key):
                    samples[key].append(int(row[key]))
    api_log = folder / "api.log"
    if api_log.is_file():
        with api_log.open(encoding="utf-8", errors="replace") as handle:
            samples["pool_timeouts"].append(sum("pool_timeout" in line for line in handle))
    peaks = {key: max(values) for key, values in samples.items() if values}
    rss_medians = [median(samples[key]) if samples[key] else None for key in ("first_rss", "last_rss")]
    return peaks, rss_medians


def load_run(folder, job):
    path = saved_result_path(folder, job)
    result = read_json(path)
    if not result:
        return None
    raw = path.parent
    metadata = read_json(raw / "metadata.json")
    counts = request_counts(raw)
    summary = summarize_result(result, counts)
    scenario = result.get("scenario", job["name"].split("_")[0])
    workload = metadata.get("workload", "")
    pool = metadata.get("db_pool_size")
    if scenario == "S9" and (not workload or pool is None):
        _, workload, pool, _ = job["name"].split("_")
        pool = int(pool.removeprefix("p"))
    duration = metadata.get("steady_seconds")
    for kind in ("master", "local"):
        observed_users = [int(row["users"]) for row in rows(raw / f"concurrency_{kind}.csv") if row["phase"] == "steady"]
        if observed_users:
            break
    peaks, rss_medians = resource_stats(raw, metadata)
    checks = result.get("scenario_checks") or read_json(raw / "scenario_checks.json")
    metrics = result.get("metrics", {})
    return dict(
        job=job["name"], group=(int(scenario[1:]), workload if scenario == "S9" else "", pool if scenario == "S9" else 0),
        metadata=metadata, counts=counts, summary=summary, metrics=metrics, checks=checks.get("checks", {}),
        evidence=checks.get("evidence", {}), peaks=peaks, rss_medians=rss_medians,
        duration=duration, users=min(observed_users, default=None),
        rps=(summary["http_requests"] / duration if duration and summary["http_requests"] is not None else None),
        read_p95=max((item["p95_ms"] for name, item in metrics.items() if name.startswith("GET /concerts")), default=None),
        hold_p95=max((item["p95_ms"] for name, item in metrics.items() if name.startswith("POST /orders [")), default=None),
    )


def number(value, decimals=2):
    if value is None:
        return "—"
    return f"{value:,.{decimals}f}".translate(str.maketrans(",.", ".,"))


def span(values, decimals=2):
    present = [value for value in values if value is not None]
    if not present:
        return "—"
    low, high = number(min(present), decimals), number(max(present), decimals)
    return low if low == high else f"{low}–{high}"


def average(values):
    present = [value for value in values if value is not None]
    return mean(present) if present else None


def table(headers, records):
    return ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |",
            *("| " + " | ".join(map(str, row)) + " |" for row in records), ""]


def group_label(group):
    scenario, workload, pool = group
    return f"S9 {workload}/{pool}" if scenario == 9 else f"S{scenario}"


def status_label(value):
    return {True: "Đạt", False: "Trượt", None: "Thiếu dữ liệu"}[value]


def relative_link(target, report):
    try:
        return os.path.relpath(target, report.parent).replace(os.sep, "/")
    except ValueError:
        return target.as_uri()


def write_report(folder, state, report):
    """Dựng báo cáo từ các lượt đã có kết quả, kể cả đợt đang dở hoặc đã lưu trước đây."""
    grouped = defaultdict(list)
    for job in state["jobs"]:
        if job.get("result_path") and (run := load_run(folder, job)):
            grouped[run["group"]].append(run)
    groups = sorted(grouped.items())
    runs = [run for _, group in groups for run in group]
    counts = Counter(run["summary"]["status"] for run in runs)
    stock_passed = sum(run["summary"]["inventory_ok"] is True for run in runs)
    stock_failed = sum(run["summary"]["inventory_ok"] is False for run in runs)
    commits = sorted({run["metadata"]["git_commit"][:7] for run in runs if run["metadata"].get("git_commit")})
    lines = ["# Báo cáo kiểm tải hệ thống đặt vé concert", "",
             f"Đợt chạy `{folder.name}` có kết quả **{len(runs)}/{len(state['jobs'])} lượt**. "
             f"Đã đạt **{counts['PASS']} lượt**, trượt **{counts['FAIL']} lượt** và "
             f"thiếu bằng chứng để kết luận ở **{counts['INCONCLUSIVE']} lượt**.", ""]
    failed_jobs = [job["name"] for job in state["jobs"] if job["status"] == "ERROR"]
    if failed_jobs:
        lines += ["Các lượt gặp lỗi trước khi lưu được kết quả " + ", ".join(f"`{job}`" for job in failed_jobs) + ".", ""]
    if commits:
        lines.extend(["Commit đã đo " + ", ".join(f"`{commit}`" for commit in commits) + ".", ""])
    lines += ["## 1. Kịch bản", ""]
    lines += table(["Kịch bản / cấu hình", "Lượt có kết quả", "Người dùng cấu hình", "Giây steady", "Hành vi kiểm tra"], (
        (group_label(key), len(group), span([r["metadata"].get("users") for r in group], 0),
         span([r["duration"] for r in group], 0), SCENARIOS[f"S{key[0]}"]) for key, group in groups
    ))
    lines += ["## 2. Hiệu năng và khả năng chịu tải", "",
              "Thông lượng và tỷ lệ lỗi lấy từ các yêu cầu HTTP trong pha steady. "
              "Các mẫu QUEUE, INBOX, WAITING, VERIFY và SWEEPER được đo riêng. "
              "Các lượt cũ thiếu CSV dùng số tổng hợp đã lưu, còn phần phân loại lỗi ghi thiếu dữ liệu.", ""]
    lines += table(["Kịch bản / cấu hình", "Người dùng thực tế", "HTTP req/s", "Lỗi HTTP (%)", "p95 đọc catalog (ms)",
                    "p95 POST /orders (ms)", "Kết quả runner"], (
        (group_label(key), span([r["users"] for r in group], 0), span([r["rps"] for r in group]),
         span([100 * r["summary"]["failure_ratio"] for r in group if r["summary"]["failure_ratio"] is not None]),
         span([r["read_p95"] for r in group]), span([r["hold_p95"] for r in group]),
         ", ".join(f"{name} × {count}" for name, count in Counter(r["summary"]["status"] for r in group).items()))
        for key, group in groups
    ))

    lines += ["## 3. Đúng đắn dưới tranh chấp", "",
              f"Đối soát kho đạt **{stock_passed}/{len(runs)} lượt**, trượt **{stock_failed} lượt**. "
              f"Có **{len(runs) - stock_passed - stock_failed} lượt** thiếu kết quả đối soát.", ""]
    check_labels = {
        "flash_exactly_500_held_no_paid": "Giữ đúng 500 vé chưa thanh toán",
        "idempotency_one_order_per_key_and_request": "Một đơn cho mỗi khóa idempotency và yêu cầu",
        "each_refund_gateway_called_once": "Cổng hoàn tiền được gọi đúng một lần cho mỗi khoản",
        "300_payments_and_sold_quantity_match": "Đơn đã thanh toán khớp số vé đã bán",
        "no_duplicate_transaction_events": "Giao dịch có khóa duy nhất",
    }
    lines += table(["Lượt", "Kiểm tra", "Kết quả"], (
        (r["job"], label, status_label(r["checks"][key]))
        for r in runs for key, label in check_labels.items() if key in r["checks"]
    ))

    lines += ["## 4. Phân loại lỗi", "",
              "Mã 0 biểu thị lượt gửi không nhận được mã HTTP. Cột số lượt có CSV cho biết phạm vi dùng để cộng số lỗi.", ""]
    for_errors = [(key, group, [r["counts"] for r in group if r["counts"] is not None]) for key, group in groups]
    lines += table(["Kịch bản / cấu hình", "Lượt có CSV", *ERROR_COLUMNS.values()], (
        (group_label(key), f"{len(samples)}/{len(group)}",
         *(number(sum(sample[name] for sample in samples), 0) if samples else "—" for name in ERROR_COLUMNS))
        for key, group, samples in for_errors
    ))

    lines += ["## 5. Tài nguyên", "", "Các cột dùng khoảng đỉnh trong pha steady, riêng pool timeout là số dòng log của từng lượt.", ""]
    lines += table(["Kịch bản / cấu hình", *RESOURCE_COLUMNS.values()], (
        (group_label(key), *(span([r["peaks"].get(name) for r in group], 1 if index < 4 else 0)
                            for index, name in enumerate(RESOURCE_COLUMNS))) for key, group in groups
    ))
    for run in runs:
        if run["group"][0] == 8 and all(value is not None for value in run["rss_medians"]):
            first, last = run["rss_medians"]
            connections = run["evidence"].get("pg_connections_first_last_median")
            pg = f" Kết nối PG trung vị từ {number(connections[0], 0)} đến {number(connections[1], 0)}." if connections else ""
            lines += [f"- **{run['job']}** có RSS API trung vị {number(first)} và {number(last)} MiB ở 5 phút đầu và cuối.{pg}"]

    lines += ["", "## 6. Khả năng mở rộng", "", "Thông lượng, độ trễ và lỗi là trung bình theo lượt của mỗi cấu hình S9.", ""]
    lines += table(["Cấu hình", "Lượt đo", "HTTP req/s", "p95 POST /orders (ms)", "Lỗi HTTP (%)", "CPU DB đỉnh (%)"], (
        (group_label(key), len(group), number(average(r["rps"] for r in group)), number(average(r["hold_p95"] for r in group)),
         number(average(100 * r["summary"]["failure_ratio"] for r in group if r["summary"]["failure_ratio"] is not None)),
         span([r["peaks"].get("db_cpu") for r in group])) for key, group in groups if key[0] == 9
    ))
    chart = folder / "scalability.svg"
    if chart.is_file():
        lines += [f"[Biểu đồ S9](<{relative_link(chart, report)}>).", ""]

    lines += ["## 7. Chịu lỗi và phục hồi", ""]
    recovery_rows = []
    for run in runs:
        if run["group"][0] != 10:
            continue
        evidence = run["evidence"]
        normal = evidence.get("normal_window_requests", 0)
        normal_pct = 100 * evidence["normal_window_errors"] / normal if normal else None
        statuses = evidence.get("503_by_error_code_after_fault_start")
        recovery_rows.append((run["job"], status_label(run["checks"].get("fault_was_injected")),
                              number(sum(statuses.values()) if statuses is not None else None, 0),
                              status_label(run["checks"].get("503_has_retry_after")),
                              number(evidence.get("recovery_seconds_after_db_ready"), 3),
                              number(evidence.get("outage_unexpected_errors"), 0), number(normal_pct)))
    lines += table(["Lượt", "Xác nhận gây lỗi", "503 sau mốc gây lỗi", "Retry-After", "DB sẵn sàng → HTTP thành công (s)",
                    "Lỗi bất thường trong sự cố", "Lỗi ngoài sự cố (%)"], recovery_rows)

    lines += ["## 8. Độ trễ nghiệp vụ", "", "Thời gian webhook đến QR lấy từ log sự kiện. Độ trễ giữ vé và hết hạn lấy từ mẫu Locust.", ""]
    lines += table(["Lượt", "p95 giữ vé đầu-cuối (ms)", "p95 trễ hết hạn (ms)", "Hồi kho sau hạn cuối (s)", "p95 webhook → QR (ms)"], (
        (run["job"], number(run["metrics"].get("QUEUE order request end-to-end", {}).get("p95_ms")),
         number(run["metrics"].get("SWEEPER expiry lag", {}).get("p95_ms")),
         number(run["evidence"].get("stock_recovered_seconds_after_last_expiry")),
         number(run["evidence"].get("webhook_to_qr", {}).get("p95_ms"))) for run in runs
    ))

    lines += ["## Kết luận", "",
              f"Có kết quả cho {len(runs)}/{len(state['jobs'])} lượt. Tổng hợp độc lập số yêu cầu HTTP từ CSV và giữ kết luận từng lượt của runner. "
              f"[Log và dữ liệu gốc](<{relative_link(folder, report)}>) · [Tiến độ từng lượt](<{relative_link(folder / 'progress.json', report)}>)", "",
              "## Phụ lục số đo theo endpoint", "", "Các phân vị độ trễ dùng số liệu nearest-rank theo từng lượt, tính bằng mili giây.", ""]
    for key, group in groups:
        endpoint_runs = defaultdict(list)
        for run in group:
            for name, metrics in run["metrics"].items():
                if name.split()[0] in HTTP_METHODS:
                    endpoint_runs[name].append((metrics, run["duration"]))
        lines += ["<details>", f"<summary>{group_label(key)}</summary>", ""]
        lines += table(["Endpoint", "Lượt có mẫu", "Số mẫu", "Req/s", "p50 (ms)", "p95 (ms)", "p99 (ms)"], (
            (f"`{name}`", f"{len(items)}/{len(group)}", span([m["count"] for m, _ in items], 0),
             span([m["count"] / seconds for m, seconds in items if seconds]),
             *(span([m[metric] for m, _ in items]) for metric in ("p50_ms", "p95_ms", "p99_ms")))
            for name, items in sorted(endpoint_runs.items())
        ))
        lines += ["</details>", ""]
    report.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=report.parent, delete=False) as temporary:
        temporary.write("\n".join(lines) + "\n")
    temporary_path = Path(temporary.name)
    try:
        temporary_path.replace(report)
    finally:
        temporary_path.unlink(missing_ok=True)
