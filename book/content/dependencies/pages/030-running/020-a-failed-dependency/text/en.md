In this run, `run()` of [ingest-payments](@ingest-payments) raises an error, and the task gets ERROR. The other tasks of its generation complete.

Before a generation starts, the runner checks again each dependency that has not passed, because its work can be done by now. The check of ingest-payments returns False, so it gets FAILED, and [validate](@validate) gets BLOCKED. The reason is under the card.

The block passes on: [transform](@transform) and [deploy](@deploy) get BLOCKED too. Validate and transform end as FAILED, because the runner checks each of them again before the next generation.

[reconcile](@reconcile) depends only on ingest-orders, so it runs and completes.
