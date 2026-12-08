param([int]$Repeat = 3, [int]$LocustWorkers = 4, [ValidateSet('pool', 'workers')][string]$Matrix = 'pool')
$ErrorActionPreference = 'Stop'
# Chạy từ thư mục gốc; DATABASE_URL phải trỏ tới PostgreSQL thử nghiệm đang chạy.
# pool: một API worker, DB_POOL_SIZE 5/10/20. workers: 1/2/4 API worker, tổng kết nối DB quanh 20 + 10.
$configs = if ($Matrix -eq 'pool') {
    @(5, 10, 20) | ForEach-Object { @{ Label = "pool=$_"; Args = @('--db-pool-size', $_) } }
} else {
    @(@(1, 20, 10), @(2, 10, 5), @(4, 5, 3)) | ForEach-Object {
        @{ Label = "workers=$($_[0])"; Args = @('--api-workers', $_[0], '--db-pool-size', $_[1], '--db-max-overflow', $_[2]) }
    }
}
foreach ($config in $configs) {
    foreach ($workload in @('flash', 'funnel')) {
        & .\.venv\Scripts\python.exe -m loadtest.run S9 --workload $workload @($config.Args) --start-api --prepare `
            --locust-workers $LocustWorkers --repeat $Repeat
        if ($LASTEXITCODE -ne 0) { throw "S9 thất bại: workload=$workload $($config.Label)" }
    }
}
