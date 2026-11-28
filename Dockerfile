FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TSETMC_APP_DIR=/app \
    TSETMC_DATA_DIR=/data \
    TZ=Asia/Tehran

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# The repository currently stores the reviewed source snapshot as a ZIP.
COPY tsetmc_holders_for_github.zip /tmp/tsetmc_holders_for_github.zip
RUN python - <<'PY'
import pathlib, shutil, zipfile
archive = pathlib.Path("/tmp/tsetmc_holders_for_github.zip")
temporary = pathlib.Path("/tmp/source")
with zipfile.ZipFile(archive) as zf:
    zf.extractall(temporary)
source = temporary / "tsetmc_holders"
if not (source / "main.py").is_file():
    raise SystemExit("The source ZIP does not contain tsetmc_holders/main.py")
shutil.copytree(source, "/app", dirs_exist_ok=True)
for path in pathlib.Path("/app").rglob("__pycache__"):
    shutil.rmtree(path, ignore_errors=True)
for name in ("output", ".pytest_cache"):
    shutil.rmtree(pathlib.Path("/app") / name, ignore_errors=True)
shutil.rmtree(pathlib.Path("/app/data/logs"), ignore_errors=True)
shutil.rmtree(temporary, ignore_errors=True)
archive.unlink(missing_ok=True)
PY

COPY collector_daemon.py runtime_patch.py /opt/tsetmc/
RUN python /opt/tsetmc/runtime_patch.py /app \
    && pip install --no-cache-dir -r /app/requirements.txt

ENTRYPOINT ["python", "/opt/tsetmc/collector_daemon.py"]
