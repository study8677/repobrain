# Handle partial project status in CI

A trusted project manifest can select a local web checkout and a worker
checkout that is not available yet. Use `rb-refresh --status` rather than
refreshing knowledge. Exit 3 reports partial coverage, not unusable JSON.

```python
import json
import subprocess


def read_status(*selection):
    result = subprocess.run(
        ["rb-refresh", "--status", "--project", "shop.json", *selection],
        capture_output=True, text=True, check=False,
    )
    if result.returncode not in (0, 3):
        raise RuntimeError(f"Status failed: {result.stderr}")
    report = json.loads(result.stdout)
    unavailable = [
        row["id"] for row in report["repos"]
        if row["state"] == "unavailable"
    ]
    return result.returncode, report, unavailable


code, original, unavailable = read_status()
print("Initial project status:", code, original)
print("Unavailable members:", unavailable)
# Keep original as the CI report, including its partial flag.
```

Once the missing worker checkout is made available by the CI checkout
step, retry only its status:

```python
retry_code, worker_status, unavailable = read_status("--repo", "worker")
print("Worker-only status:", retry_code, worker_status)
```

The second report covers only worker. Even exit 0 here does not mean
the original whole-project check passed. Preserve both results, and
rerun the full read-only status check if the pipeline requires a
current whole-project report. Do not automatically initialize, refresh,
or modify the project manifest as recovery.
