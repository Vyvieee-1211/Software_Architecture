"""Tổng hợp ba lượt mỗi cấu hình và vẽ throughput/p95/lỗi S9 bằng SVG độc lập.

S9 có hai ma trận, đọc từ tên lượt của bộ chạy:
- `S9_<workload>_p<pool>_r<n>`: một API worker, đổi DB_POOL_SIZE → scalability.svg
- `S9_<workload>_w<workers>_r<n>`: đổi số API worker, tổng kết nối DB giữ cố định → scalability_workers.svg
"""
import csv
import json
import re
from collections import defaultdict
from statistics import mean

JOB_NAME = re.compile(r"^S9_(?P<workload>flash|funnel)_(?P<axis>[pw])(?P<value>\d+)_r\d+$")


def _peaks(resources_path, db_container):
    api_cpu = db_cpu = 0.0
    with resources_path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row.get("phase") != "steady":
                continue
            api_cpu = max(api_cpu, float(row.get("api_cpu_percent") or 0))
            for container in json.loads(row["docker_stats_json"] or "[]"):
                name = container.get("Name", "")
                if name == db_container or (not db_container and "-db-" in name):
                    db_cpu = max(db_cpu, float(container.get("CPUPerc", "0%").rstrip("%")))
    return api_cpu, db_cpu


def _chart(path, title, x_label, means, x_values):
    """Ba ô: throughput HTTP, p95 POST /orders, tỷ lệ lỗi HTTP; mỗi workload một đường."""
    panels = (("http_rps", "HTTP requests / giây"), ("hold_p95_ms", "p95 POST /orders (ms)"),
              ("error_percent", "Tỷ lệ lỗi HTTP (%)"))
    height = 90 + len(panels) * 320
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="820" height="{height}" viewBox="0 0 820 {height}">',
             f'<rect width="820" height="{height}" fill="white"/>',
             '<g font-family="Arial,sans-serif" font-size="13" fill="#172033">',
             f'<text x="45" y="26" font-size="20">{title}</text>']
    colors = {"flash": "#2563eb", "funnel": "#059669"}
    step_x = 580 / max(len(x_values) - 1, 1)
    positions = {value: 130 + index * step_x for index, value in enumerate(x_values)}
    for panel, (metric, label) in enumerate(panels):
        top = 65 + panel * 320
        ceiling = max((v[metric] or 0 for v in means.values()), default=1) * 1.1 or 1
        parts += [f'<text x="55" y="{top}">{label}</text>',
                  f'<path d="M80 {top+15} V{top+240} H750" fill="none" stroke="#94a3b8"/>']
        for step in range(5):
            y = top + 240 - step * 225 / 4
            parts.append(f'<text x="12" y="{y+4:.1f}">{ceiling*step/4:.1f}</text>')
        for value, x in positions.items():
            parts.append(f'<text x="{x-8:.0f}" y="{top+263}">{value}</text>')
        parts.append(f'<text x="700" y="{top+280}">{x_label}</text>')
        for workload, color in colors.items():
            points = []
            for value, x in positions.items():
                group = means.get((workload, value))
                if group is None or group[metric] is None:
                    continue
                y = top + 240 - group[metric] / ceiling * 225
                points.append(f"{x:.0f},{y:.1f}")
                parts.append(f'<circle cx="{x:.0f}" cy="{y:.1f}" r="4" fill="{color}"/>')
            parts.append(f'<polyline points="{" ".join(points)}" stroke="{color}" fill="none" stroke-width="2"/>')
    parts += [f'<text x="90" y="{height-20}" fill="#2563eb">flash</text>',
              f'<text x="190" y="{height-20}" fill="#059669">funnel</text>',
              f'<text x="290" y="{height-20}">Đối chiếu số lượt, lỗi, CPU API/DB trong scalability.csv.</text>',
              '</g></svg>']
    path.write_text("\n".join(parts), encoding="utf-8")


def write_scalability(folder, state):
    records = []
    for job in state["jobs"]:
        match = JOB_NAME.match(job["name"])
        if not match or not job.get("result_path"):
            continue
        result_path = folder / job["result_path"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        metadata = json.loads(result_path.with_name("metadata.json").read_text(encoding="utf-8"))
        values = [v["p95_ms"] for key, v in result["metrics"].items() if key.startswith("POST /orders [")]
        api_cpu, db_cpu = _peaks(result_path.with_name("resources.csv"), metadata.get("db_container"))
        records.append({"job": job["name"], "matrix": "workers" if match["axis"] == "w" else "pool",
                        "workload": metadata["workload"], "api_workers": metadata.get("api_workers") or 1,
                        "pool_size": metadata["db_pool_size"], "db_max_overflow": metadata.get("db_max_overflow"),
                        "status": result["status"], "http_rps": result["http_requests"] / metadata["steady_seconds"],
                        "hold_p95_ms": max(values) if values else None,
                        "api_peak_cpu_percent": api_cpu, "db_peak_cpu_percent": db_cpu,
                        "error_ratio": result["failure_ratio"]})
    if not records:
        return
    with (folder / "scalability.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]))
        writer.writeheader(); writer.writerows(records)
    for matrix, axis, values, filename, title, x_label in (
            ("pool", "pool_size", (5, 10, 20), "scalability.svg",
             "S9: trung bình theo kích thước pool với một API worker", "DB_POOL_SIZE"),
            ("workers", "api_workers", (1, 2, 4), "scalability_workers.svg",
             "S9: trung bình theo số API worker (tổng kết nối DB cố định)", "API worker")):
        groups = defaultdict(list)
        for row in records:
            if row["matrix"] == matrix:
                groups[(row["workload"], row[axis])].append(row)
        if not groups:
            continue
        means = {key: {"http_rps": mean(r["http_rps"] for r in rows),
                       "hold_p95_ms": mean(r["hold_p95_ms"] for r in rows if r["hold_p95_ms"] is not None)
                          if any(r["hold_p95_ms"] is not None for r in rows) else None,
                       "error_percent": mean(r["error_ratio"] for r in rows) * 100,
                       "runs": len(rows)} for key, rows in groups.items()}
        _chart(folder / filename, title, x_label, means, values)
