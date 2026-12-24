The switches change the run of the delivery workflow:

- `--legacy` makes [ingest-legacy](@ingest-legacy) eligible.
- `--filter transform` makes a batch of [transform](@transform) alone.
- The third switch makes `run()` of [ingest-payments](@ingest-payments) raise an error.
