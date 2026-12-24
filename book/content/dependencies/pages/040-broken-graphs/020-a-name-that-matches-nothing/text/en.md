[reconcile](@reconcile) declares `"ingest-order"`, and the task is named [ingest-orders](@ingest-orders). None of the three tables holds the string.

Winslow raises `MisconfigurationError` when it builds the graph, and the message names the task and the string. A stale name thus shows at startup, before any task runs.
