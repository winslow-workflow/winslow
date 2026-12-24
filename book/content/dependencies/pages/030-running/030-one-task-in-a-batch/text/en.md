A batch holds the tasks that a run selects. In headless mode, `--filter transform` selects one task. In the web UI, the run button of a task makes a batch of that task, and run all makes a batch of the tasks that the filter shows.

The runner checks the dependencies of the batch, and it runs only the tasks of the batch. Here the state folder is empty: the check of [validate](@validate) returns False, so validate gets FAILED and [transform](@transform) gets BLOCKED.

To run transform, first run validate and the tasks that validate depends on, or run the whole workflow.
