# Handle partial project status in CI

The bundled [shop.json](shop.json) manifest selects a local `web` checkout
and an `api` checkout that may not be available yet. Run the examples from
the directory containing your copy of `shop.json`. Use `rb-refresh --status` rather than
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

Once the missing api checkout is made available by the CI checkout
step, retry only its status:

```python
retry_code, api_status, unavailable = read_status("--repo", "api")
print("API-only status:", retry_code, api_status)
```

The second report covers only api. Even exit 0 here does not mean
the original whole-project check passed. Preserve both results, and
rerun the full read-only status check if the pipeline requires a
current whole-project report. Do not automatically initialize, refresh,
or modify the project manifest as recovery.

## Offline fixture

With the engine installed, run the following in a disposable directory using
Bash. The fixture creates only local Git commits; status does not run a model.
Replace `/path/to/repobrain` with the source checkout path.

```bash
(
  set -eu
  fixture=$(mktemp -d)
  trap 'rm -rf -- "$fixture"' EXIT
  cp /path/to/repobrain/docs/examples/shop.json "$fixture/shop.json"
  cd "$fixture"
  make_checkout() {
    git init -q "$1"
    git -C "$1" -c user.name=Fixture -c user.email=fixture@example.invalid \
      commit -q --allow-empty -m fixture
  }
  make_checkout web
  code=0
  rb-refresh --status --project shop.json > initial.json || code=$?
  test "$code" -eq 3
  python -c 'import json; r=json.load(open("initial.json")); assert r["partial"] is True; assert [x["id"] for x in r["repos"] if x["state"] == "unavailable"] == ["api"]'
  make_checkout api
  rb-refresh --status --project shop.json --repo api > retry.json
  python -c 'import json; r=json.load(open("retry.json")); assert r["partial"] is False; assert [x["id"] for x in r["repos"]] == ["api"]'
)
```
