The group `"ingest"` matches three tasks. The `is_eligible()` method of [ingest-legacy](@ingest-legacy) returns False unless the workflow gets `--legacy`, so the task is SKIPPED.

The graph drops each arrow from a task that is not eligible. [validate](@validate) thus depends on two tasks: [ingest-orders](@ingest-orders) and [ingest-payments](@ingest-payments).
