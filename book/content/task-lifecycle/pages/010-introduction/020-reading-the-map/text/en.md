This story follows one task through the winslow runner. The map shows the steps that the runner can take:

- A station is a step of the runner, for example [check()](@check) or [run()](@run). The [dependencies](@deps) station checks the tasks that this task depends on.
- A line is a move from one step to the next.
- An end is the status that the task ends with, for example [COMPLETED](@completed) or [FAILED](@failed).

A dot travels the route of one recorded run. The terminal above the map shows the start state, the status of the task as it changes, and the state after the run.
