import threading
import time
from types import SimpleNamespace

from collectors.pipeline import Pipeline, SymbolResult
from providers.tsetmc.models import InstrumentRef
from utils.logging_setup import get_logger


class _Repo:
    def get_progress(self, ins_code):
        return None


def test_bounded_worker_pool_pipeline_path_handles_1000_symbols():
    cfg = SimpleNamespace(force_refresh=False, incremental_update=False,
                          params_hash=lambda: "same")
    pipe = Pipeline.__new__(Pipeline)
    pipe.cfg, pipe.repo, pipe.gate, pipe.log = cfg, _Repo(), None, get_logger()
    active = 0
    peak = 0
    lock = threading.Lock()
    seen = []

    def fake_process(ins_code):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.001)
        with lock:
            seen.append(ins_code)
            active -= 1
        return SymbolResult(symbol=ins_code, ins_code=ins_code, status="completed")

    pipe.process = fake_process
    refs = [InstrumentRef(f"{i:017d}", f"S{i}", f"Symbol {i}") for i in range(1000)]
    results = pipe.process_all(refs=refs, workers=8, max_queue=16)
    assert len(results) == 1000
    assert len(seen) == 1000
    assert len(set(seen)) == 1000
    assert peak <= 8
    assert peak > 1
    assert all(r.status == "completed" for r in results)
