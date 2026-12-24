With `--legacy`, [ingest-legacy](@ingest-legacy) is eligible, and [validate](@validate) depends on all three ingest tasks. The declaration is the same.

This is the strength of a group. A task that names one task loses that dependency when the task becomes ineligible, and it can then run earlier than intended. A group keeps each eligible task of the group.
