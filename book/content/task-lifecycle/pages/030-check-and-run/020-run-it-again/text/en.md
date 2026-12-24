Here report.txt exists before the run. The first [check()](@check) passes, and the task ends there as [COMPLETED PREVIOUSLY](@previously). This status says that the work is done, and that this run did not do it.

The first check makes a workflow safe to run again. Stop a workflow halfway and start it again: each task that is done ends at its first check, and the run continues from where it stopped.
