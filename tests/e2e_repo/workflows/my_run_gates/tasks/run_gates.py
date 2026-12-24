import sys

from winslow import transient_property
from winslow.constraints import Constraint, ConstraintType

from target_base import TargetTask


class Open(Constraint):
    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        return True


class Shut(Constraint):
    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        self.reject("the gate is shut", context={"gate": "north"})


class Counted(Constraint):
    """Counts its calls, to prove that a gate after a stop is not called."""

    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        task.target["counted"] = task.target.get("counted", 0) + 1
        return True


class Passes(TargetTask):
    runnability_constraints = [Open, Counted]


class StopsAtShut(TargetTask):
    """The second gate rejects, so the third gate and can_run are not called."""

    runnability_constraints = [Open, Shut, Counted]

    def can_run(self):
        self.target["can_run called"] = True
        return True


class Refuses(TargetTask):
    def can_run(self):
        self.block_if("fuel" not in self.target, "no fuel", context={"need": "fuel"})
        return True


class Raises(TargetTask):
    def can_run(self):
        return self.target["no such key"]


class RaisesBare(TargetTask):
    def can_run(self):
        raise ValueError


class Exits(TargetTask):
    def can_run(self):
        sys.exit(3)


class Skips(TargetTask):
    """skip is not a legal signal in a gate of a run."""

    def can_run(self):
        self.skip("not today")


class RejectsByHand(TargetTask):
    """Its hook calls a constraint itself, so no constraint list converts the
    rejection."""

    def can_run(self):
        return Shut(self.workflow_config)(self)


class Breaks(Constraint):
    valid_types = {ConstraintType.RUNNABILITY}

    def apply(self, task):
        raise ValueError("the gate broke")


class BrokenGate(TargetTask):
    runnability_constraints = [Open, Breaks]


class Truthy(TargetTask):
    def can_run(self):
        return "yes"


class Interrupted(TargetTask):
    def can_run(self):
        if "interrupt" in self.target:
            raise KeyboardInterrupt
        return True


class ReadsTheBatch(TargetTask):
    """Its gate reads an execution flag and a transient property: both need
    an execution context."""

    @transient_property
    def draws(self):
        self.target["draws"] = self.target.get("draws", 0) + 1
        return self.target["draws"]

    def can_run(self):
        return not self.is_dry_run and self.draws > 0 and self.draws > 0


class Needs(TargetTask):
    """Its gate must wait for its dependency."""

    dependencies = Refuses

    def can_run(self):
        self.target["needs can_run called"] = True
        return True


class Feeds(TargetTask):
    pass


class Fed(TargetTask):
    dependencies = Feeds
