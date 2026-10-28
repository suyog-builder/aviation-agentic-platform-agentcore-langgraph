"""Smoke test: the offline demo in examples/ must keep working."""

from examples.local_demo import main


async def test_offline_demo_runs(capsys):
    await main()
    out = capsys.readouterr().out
    assert "FL310" in out and "[S1]" in out
    assert "approval_required" in out
    assert "WO0104233" in out
