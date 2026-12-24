`Transform` declares the class `Validate`. A class needs no lookup: Python resolves the name when it imports the module, and the dependency is the task of that class, [validate](@validate).

A rename or a deletion of `Validate` thus fails at import, before winslow starts. This strict form suits tasks that belong together in one workflow.
