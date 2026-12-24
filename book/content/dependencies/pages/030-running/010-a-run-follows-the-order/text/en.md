A headless run processes the tasks one generation at a time. The tasks of a generation run in parallel threads.

Before a task runs, the runner checks its dependencies. Each dependency must be COMPLETED, or in another passing status: COMPLETED PREVIOUSLY, COMPLETED WITH ERROR or FORCE SUCCESS.

Here the state folder is empty, so each task checks, runs and completes. [ingest-legacy](@ingest-legacy) stays SKIPPED, because it is not eligible.
