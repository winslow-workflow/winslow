from winslow.constraints import ClassConstraint, Constraint, ConstraintType

from target_base import TargetTask


# -- constraints ---------------------------------------------------------------


class NightShift(Constraint):
    valid_types = {ConstraintType.ELIGIBILITY}

    def apply(self, task):
        self.reject("only the night shift packs")


class DockOpen(Constraint):
    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        self.reject_if(True, "the dock is closed")
        return True


class Silent(Constraint):
    """The form without reject: a bare False, which carries no reason."""

    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        return False


class StockCounted(Constraint):
    """Unrestricted, so one rule serves a gate of one task and the success
    list of another. It cannot know which list called it: it only rejects.
    The test writes the "stock" marker to let it pass."""

    def apply(self, task):

        def has_no_stock():
            return "stock" not in task.target

        self.reject_if(
            has_no_stock,
            "the stock is not counted",
            context={"missing": ["stock"]},
        )
        return True


class NotRetired(ClassConstraint):
    valid_types = {ConstraintType.INITIALIZATION}

    def apply(self, task_class, parameters=None):
        self.reject(f"{task_class.__name__} is retired")


# -- tasks ---------------------------------------------------------------------


class RejectSkips(TargetTask):
    eligibility_constraints = [NightShift]


class RejectBlocks(TargetTask):
    runnability_constraints = [DockOpen]


class FalseBlocks(TargetTask):
    runnability_constraints = [Silent]


class SharedGate(TargetTask):
    checkability_constraints = [StockCounted]


class SharedSuccess(TargetTask):
    """The run happens and the check of the marker passes. Only the shared
    rule fails the verdict."""

    success_constraints = [StockCounted]


class Retired(TargetTask):
    initialization_constraints = [NotRetired]
