Three tasks carry the label `groups = "ingest"`. `Validate` declares `"ingest"`, and the table of groups holds the string.

A group matches each task with its label: [ingest-orders](@ingest-orders), [ingest-payments](@ingest-payments) and [ingest-legacy](@ingest-legacy). A new task with the label becomes a dependency of validate, and the declaration stays the same.
