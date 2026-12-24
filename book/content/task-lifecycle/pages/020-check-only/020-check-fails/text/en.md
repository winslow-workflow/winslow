Here report.txt does not exist. The [check()](@check) returns False, and the task is [FAILED](@failed). The task changes nothing, so it stays FAILED until something else writes the report.

A workflow of checks only is a status board. It reads your systems and shows what is true, for example the steps of a runbook that a person does by hand. A `run()` can come later, one task at a time.
