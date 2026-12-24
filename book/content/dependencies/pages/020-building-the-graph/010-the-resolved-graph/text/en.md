When a workflow starts, winslow builds a graph from the declarations. It creates the tasks and matches each declaration. Each match becomes an arrow, from the dependency to the task that depends on it.

The graph keeps a match only when two conditions hold: the matched task is eligible, and the `depends_on()` method of the depending task returns True. A dashed arrow is a match that the graph dropped.

`winslow show --initialize --with-deps` prints the graph as text, in the terminal above it.
