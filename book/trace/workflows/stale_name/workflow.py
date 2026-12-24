from winslow import Task, Workflow


class StaleName(Workflow):
    """A task name with a typo. The graph rejects it at startup."""


class IngestOrders(Task):
    def check(self):
        return True


class Reconcile(Task):
    dependencies = "ingest-order"  # The name is ingest-orders.

    def check(self):
        return True
