from unittest.mock import Mock, patch

import pytest

from kitt.remote.runtime_pool import provision_best_worker


def test_pool_best_fit_and_no_retry_after_provision(monkeypatch):
    monkeypatch.setenv("KITT_REMOTE_RUNTIME_TOKEN", "x" * 48)
    image = "example@sha256:" + "a" * 64
    nodes = [{"endpoint": "http://127.0.0.1:7348", "runtime_id": rid}
             for rid in ("big", "busy", "small")]
    params = {"conversation_id": "conv", "workers": nodes, "image": image,
              "resources": {"cpu_millis": 1000, "memory_bytes": 256 * 1024 ** 2,
                            "pids_limit": 32, "gpu_count": 0}}
    rpc = Mock()
    rpc.dispatch.side_effect = [{"binding": None}, {"binding": {"state": "RUNNING"}}]

    def report(rid, action, config):
        assert action == "capacity"
        return {"available": rid != "busy", "policy": {
            "image": image, "cpu_millis": 2000, "memory_bytes": 512 * 1024 ** 2,
            "pids_limit": 64, "gpu_count": 2 if rid == "big" else 0,
        }}

    with patch("kitt.remote.runtime_pool.RemoteRuntimeDriver._request", side_effect=report):
        result = provision_best_worker(rpc, params)
        assert result["worker"]["runtime_id"] == "small"
        assert rpc.dispatch.call_count == 2
        assert rpc.dispatch.call_args.args[1]["config"]["runtime_id"] == "small"
        rpc.reset_mock()
        rpc.dispatch.side_effect = [{"binding": None}, RuntimeError("uncertain provision")]
        with pytest.raises(RuntimeError, match="uncertain"):
            provision_best_worker(rpc, params)
        assert rpc.dispatch.call_count == 2


def test_pool_parks_capacity_only_then_provisions_once(monkeypatch):
    monkeypatch.setenv("KITT_REMOTE_RUNTIME_TOKEN", "x" * 48)
    image = "example@sha256:" + "a" * 64
    params = {
        "conversation_id": "parked", "image": image, "park_seconds": 5,
        "workers": [{"endpoint": "http://127.0.0.1:7348", "runtime_id": "parked"}],
        "resources": {"cpu_millis": 1000, "memory_bytes": 256 << 20,
                      "pids_limit": 32, "gpu_count": 0},
    }
    rpc = Mock()
    rpc.dispatch.side_effect = [{"binding": None}, {"binding": {"state": "RUNNING"}}]
    ready = {"available": True, "policy": {"image": image, **params["resources"]}}
    with patch("kitt.remote.runtime_pool.time.sleep"), patch(
        "kitt.remote.runtime_pool.RemoteRuntimeDriver._request",
        side_effect=[{"available": False, "state": "BUSY"}, ready],
    ) as probe:
        result = provision_best_worker(rpc, params)
    assert result["worker"]["runtime_id"] == "parked"
    assert probe.call_count == 2
    assert rpc.dispatch.call_count == 2


def test_pool_rejects_unbounded_parking(monkeypatch):
    rpc = Mock()
    rpc.dispatch.return_value = {"binding": None}
    with pytest.raises(ValueError, match="park_seconds"):
        provision_best_worker(rpc, {
            "conversation_id": "conv", "workers": [{}], "park_seconds": 16,
        })
    assert rpc.dispatch.call_count == 1


@pytest.mark.parametrize("sandbox", ["gvisor", "kata"])
def test_pool_never_downgrades_required_sandbox(monkeypatch, sandbox):
    monkeypatch.setenv("KITT_REMOTE_RUNTIME_TOKEN", "x" * 48)
    image = "example@sha256:" + "a" * 64
    resources = {"cpu_millis": 1000, "memory_bytes": 256 << 20,
                 "pids_limit": 32, "gpu_count": 0}
    params = {
        "conversation_id": "isolated", "image": image, "sandbox_class": sandbox,
        "workers": [{"endpoint": "http://127.0.0.1:7348", "runtime_id": "plain"}],
        "resources": resources,
    }
    rpc = Mock()
    rpc.dispatch.return_value = {"binding": None}
    report = {"available": True, "policy": {"image": image, **resources}}
    with patch("kitt.remote.runtime_pool.RemoteRuntimeDriver._request", return_value=report):
        with pytest.raises(RuntimeError, match="no available permitted worker"):
            provision_best_worker(rpc, params)
    assert rpc.dispatch.call_count == 1
    report["policy"]["sandbox_class"] = sandbox
    with patch("kitt.remote.runtime_pool.RemoteRuntimeDriver._request", return_value=report):
        provision_best_worker(rpc, params)
    assert rpc.dispatch.call_args.args[1]["config"]["sandbox_class"] == sandbox
