"""Read by Python itself when it starts a helper process for tests/huge: the
helper then sees the same small PC as the app."""
import os
if os.environ.get("HUGE_TEST_MEMORY"):
    try:
        import psutil
        from mico360.core import util
        _real, _cap, _me = util.available_memory_bytes, int(os.environ["HUGE_TEST_MEMORY"]), psutil.Process()

        def _avail():
            used = _me.memory_info().pagefile
            try:
                used += _me.parent().memory_info().pagefile
            except Exception:
                pass
            r = _real()
            return max(0, min(r if r is not None else _cap, _cap - used))
        util.available_memory_bytes = _avail
    except ImportError:
        pass
