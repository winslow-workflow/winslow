from target_base import TargetWorkflow


class MyRejections(TargetWorkflow):
    """The reject fixture: one task per constraint list, each behind a
    constraint that rejects with a reason, plus one rule shared by a gate and
    a success list, and one constraint that only returns False."""
