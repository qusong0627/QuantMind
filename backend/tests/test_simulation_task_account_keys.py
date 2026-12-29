from backend.shared.simulation_account_keys import (
    account_key,
    parse_account_identity,
    parse_account_key,
    parse_sim_task_key,
    sim_task_key,
)
from backend.shared.simulation_task_ids import LEGACY_TASK_ID


def test_legacy_account_key_unchanged():
    assert account_key("default", "10000001") == "simulation:account:default:10000001"
    assert (
        account_key("default", "10000001", task_id=LEGACY_TASK_ID)
        == "simulation:account:default:10000001"
    )


def test_task_account_key_and_parse():
    key = account_key("default", "10000001", task_id="simtask_abc")
    assert key == "simulation:account:default:10000001:task:simtask_abc"
    assert parse_account_identity(key) == (
        "default",
        "10000001",
        "CN",
        "simtask_abc",
    )
    assert parse_account_key(key) == ("default", "10000001", "CN")
    hk = account_key("default", "10000001", "HK", task_id="simtask_abc")
    assert parse_account_identity(hk) == (
        "default",
        "10000001",
        "HK",
        "simtask_abc",
    )


def test_sim_task_runtime_key():
    key = sim_task_key("default", "10000001", "simtask_abc")
    assert parse_sim_task_key(key) == ("default", "10000001", "simtask_abc")
