The graph sorts the tasks into generations. A task with no dependency is in generation 0. Each other task is one generation after the highest generation among its dependencies.

A run processes the generations in order. The numbers on the cards are the positions of the tasks in the pipeline, the numbers that `winslow show --with-deps` prints. Inside a generation, the tasks sort by their groups, then by their names.
