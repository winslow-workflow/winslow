The three tasks of this workflow depend on each other in a circle. [test](@test) declares the class `Build`, [publish](@publish) declares the name `"test"`, and [build](@build) declares the class name `"Publish"`.

Each declaration matches a task. Together they make a cycle, and a cycle has no first task. Winslow finds the cycle when it builds the graph, before any task runs, and raises `CyclicalDependencyError`. The message names the tasks of the cycle in order.
