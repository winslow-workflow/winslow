This task has a `run()` that writes the report:

```python
REPORT = Path("report.txt")


class WriteReport(Task):
    def run(self):
        REPORT.write_text("sales: 42\n")

    def check(self):
        return REPORT.exists()
```

Here report.txt does not exist. The task takes this route:

- The first [check()](@check) returns False, and the runner writes FAILED. With a `run()`, a failed check is the start of the work.
- The [dependencies](@deps) pass, because this task has none.
- [run()](@run) writes the report.
- The [check after the run](@recheck) returns True, and the task is [COMPLETED](@completed).

The second check decides the status. When `run()` returns and the check still returns False, the task ends as [FAILED](@failed).
