"""The CI eval gate."""

from evals.run_evals import gate


def test_eval_gate_fails_on_a_drop_of_more_than_5_points():
    base = {"item_recall_at_6": 1.0, "fact_recall_at_6": 0.97, "number_accuracy": 1.0}
    assert gate({**base, "fact_recall_at_6": 0.93}, base) == []  # 4 points: allowed
    failed = gate({**base, "item_recall_at_6": 0.90, "number_accuracy": 0.96}, base)
    assert len(failed) == 1 and failed[0].startswith("item_recall_at_6")
