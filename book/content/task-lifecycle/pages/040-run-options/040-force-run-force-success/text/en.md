When both options are set, `--force-run` comes first. The runner skips the first check, checks the dependencies, and calls [run()](@run), which writes the report.

Then `--force-success` takes the place of the [check after the run](@recheck). The task ends as [FORCE SUCCESS](@forced). The run happens, and no check confirms it.

Without `--force-run`, `--force-success` ends the task at once, also when `--dry-run` is set.
