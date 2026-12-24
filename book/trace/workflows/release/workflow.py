from winslow import Task, Workflow


class Release(Workflow):
    """A premier task, a terminal task and two tasks between them."""


class Authenticate(Task):
    is_premier = True

    def check(self):
        return True


class Build(Task):
    def check(self):
        return True


class Test(Task):
    dependencies = Build

    def check(self):
        return True


class NotifyTeam(Task):
    is_terminal = True

    def check(self):
        return True
