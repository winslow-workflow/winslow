`Reconcile` declares the string `"ingest-orders"`. Winslow looks up a string in three tables of the task registry: the task names, the class names and the groups. It combines the matches of all three tables.

Here only the table of task names holds the string, and it matches one task, [ingest-orders](@ingest-orders). The name of a task is its class name in kebab case: `IngestOrders` becomes `ingest-orders`. The string `"IngestOrders"` is in the table of class names, and it matches the same task.

A string needs no import, so it suits a task that another team owns. Pin the name with `name = "..."` on the class, and the dependency keeps working after a rename of the class.
