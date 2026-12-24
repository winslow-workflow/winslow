`Deploy` declares a tuple: the classes `Transform` and `Reconcile`, and the group `"checks"`. Each entry matches on its own.

The matches of all entries together are the dependencies of deploy: [transform](@transform), [reconcile](@reconcile), [security-scan](@security-scan) and [style-check](@style-check).
