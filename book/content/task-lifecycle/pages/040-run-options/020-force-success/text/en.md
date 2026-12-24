`--force-success` marks a task as done with no work. The runner skips the checks, the dependencies and `run()`. The task goes straight to [FORCE SUCCESS](@forced).

Here report.txt does not exist, before and after the run. FORCE SUCCESS is a passing status, so each task that depends on this one can run. It is a status of its own, so the history shows that no check confirmed the work.

An example is a step that a person did by hand.
