from target_base import TargetWorkflow


class MyRunGates(TargetWorkflow):
    """The runnability fixture: one task per outcome of a gate of a run, for
    the read that calls the gates outside a batch."""
