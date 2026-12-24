`--force-run` does work again that looks done. Here report.txt already exists. The runner skips the first check, goes to the [dependencies](@deps), and calls [run()](@run), which writes the report again.

The other steps stay. The [check after the run](@recheck) decides the status, and this task ends as [COMPLETED](@completed).

Use it when the check cannot see that the work is out of date, for example a report that exists but holds old numbers.
