import asyncio

from golden_gate.core.adapter import AdapterError, DeviceState
from golden_gate.core.jobs import STATUS_ACTION, JobManager, JobState
from golden_gate.core.registry import Registry
from tests.fakes import KINDS, FakeLink, cfg


def manager(*configs, link=None, **kw):
    reg = Registry(list(configs), kinds=KINDS)
    link = link or FakeLink()
    return reg, link, JobManager(reg, links={"wifi_ap": link}, backoff=0, **kw)


async def test_fifo_per_device_and_status_refresh():
    reg, link, jm = manager(cfg("p"))
    jobs = [jm.submit("p", "beep", {"text": str(i)}) for i in range(5)]
    await jm.wait_idle()
    printer = reg.get("p").adapter
    assert [r[1]["text"] for r in printer.runs] == ["0", "1", "2", "3", "4"]
    assert all(j.state == JobState.DONE and j.progress == 1.0 for j in jobs)
    assert reg.get("p").status["prints_remaining"] == 10
    await jm.close()


async def test_wifi_devices_take_turns_on_wlan0_and_leave_the_ap():
    reg, link, jm = manager(cfg("a"), cfg("b"), cfg("c"))
    for dev in "abc":
        reg.get(dev).adapter.slow = 0.01
        jm.submit(dev, "beep", {})
        jm.submit(dev, "beep", {})
    await jm.wait_idle()
    assert link.max_joined == 1, "never two APs at once"
    assert link.joined == set(), "AP left once each queue drained"
    for dev in "abc":
        assert [c for c in link.calls if c[1] == dev] == [("up", dev), ("down", dev)], "one join per batch"
        assert reg.get(dev).state == DeviceState.OFFLINE
    await jm.close()


async def test_ble_device_does_not_wait_for_the_wifi_radio():
    reg, link, jm = manager(cfg("wifi"), cfg("ble", kind="fake_ble"))
    reg.get("wifi").adapter.slow = 0.2
    slow = jm.submit("wifi", "beep", {})
    await asyncio.sleep(0.01)
    fast = jm.submit("ble", "beep", {})
    for _ in range(50):
        if fast.state == JobState.DONE:
            break
        await asyncio.sleep(0.005)
    assert fast.state == JobState.DONE and slow.state == JobState.RUNNING
    await jm.wait_idle()
    await jm.close()


async def test_connect_retries_then_succeeds():
    reg, link, jm = manager(cfg("p"), link=FakeLink(fail_up=1))
    reg.get("p").adapter.connect_failures = 1
    job = jm.submit("p", "beep", {})
    await jm.wait_idle()
    assert job.state == JobState.DONE
    assert [c[0] for c in link.calls] == ["up", "down", "up", "down", "up", "down"]
    await jm.close()


async def test_connect_gives_up_after_attempts():
    reg, link, jm = manager(cfg("p"), connect_attempts=2)
    reg.get("p").adapter.connect_failures = 5
    job = jm.submit("p", "beep", {})
    await jm.wait_idle()
    assert job.state == JobState.FAILED and job.error == "printer did not answer"
    d = reg.get("p")
    assert d.state == DeviceState.ERROR and d.last_error == "printer did not answer"
    assert d.adapter.connects == 2
    await jm.close()


async def test_dropped_print_is_not_retried_and_next_job_reconnects():
    reg, link, jm = manager(cfg("p"))
    printer = reg.get("p").adapter
    printer.fail_run = AdapterError("connection lost mid-print")
    failed = jm.submit("p", "print", {"image": "/x.png", "copies": 1})
    ok = jm.submit("p", "print", {"image": "/y.png", "copies": 1})
    await jm.wait_idle()
    assert failed.state == JobState.FAILED and failed.error == "connection lost mid-print"
    assert ok.state == JobState.DONE
    assert [r[1]["image"] for r in printer.runs] == ["/x.png", "/y.png"], "the failed print ran exactly once"
    assert printer.connects == 2, "reconnected for the next job"
    await jm.close()


async def test_adapter_bug_is_reported_without_internals():
    reg, link, jm = manager(cfg("p"))
    reg.get("p").adapter.fail_run = RuntimeError("secret internal detail pin=9999")
    job = jm.submit("p", "beep", {})
    await jm.wait_idle()
    assert job.error == "internal error (RuntimeError)"
    ok = jm.submit("p", "beep", {})
    await jm.wait_idle()
    assert ok.state == JobState.DONE, "worker survived"
    await jm.close()


async def test_status_job_and_job_list_pruning():
    reg, link, jm = manager(cfg("p"), keep_jobs=3)
    for _ in range(5):
        jm.submit("p", STATUS_ACTION, {})
        await jm.wait_idle()
    assert len(jm.jobs) <= 4
    assert reg.get("p").adapter.runs == [], "status jobs don't run an adapter action"
    assert jm.list()[0].seq > jm.list()[-1].seq
    await jm.close()


async def test_shutdown_mid_job_marks_it_failed_not_running():
    reg, link, jm = manager(cfg("p"))
    reg.get("p").adapter.slow = 10
    job = jm.submit("p", "beep", {})
    for _ in range(100):
        if job.state == JobState.RUNNING:
            break
        await asyncio.sleep(0.005)
    await jm.close()
    assert job.state == JobState.FAILED and job.error == "cancelled: service stopped"
    assert job.finished_at is not None
