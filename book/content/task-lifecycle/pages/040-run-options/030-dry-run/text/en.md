`--dry-run` takes the route of a run, with one change: the runner calls [dry_run()](@dry) in place of `run()`. A task overrides `dry_run()` to report what it would do. The default `dry_run()` makes no change.

So the [check after the run](@recheck) sees the world as it is. report.txt does not exist, the check returns False, and the task ends as [FAILED](@failed). This FAILED is correct, because the work is not done.

A dry run keeps the first [check()](@check). A task whose work is done ends there as COMPLETED PREVIOUSLY, as in a run with no option. The tasks that reach [dry_run()](@dry) are the tasks that a real run would do.
