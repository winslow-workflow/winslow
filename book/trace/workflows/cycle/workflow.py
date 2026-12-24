from winslow import Task, Workflow


class Cycle(Workflow):
    """Three tasks that depend on each other in a circle. The graph rejects it."""


class Build(Task):
    dependencies = "Publish"  # A class name as a string closes the circle.

    def check(self):
        return True


class Test(Task):
    dependencies = Build

    def check(self):
        return True


class Publish(Task):
    dependencies = "test"

    def check(self):
        return True
