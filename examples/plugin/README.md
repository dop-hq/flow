# dopflow-example-plugin

The reference plugin for [dopflow](https://github.com/dop-hq/flow): copy it to start your own. It registers two plugin sockets by entry point:

- `example-log` in `dopflow.notifiers`: appends each round and run event as one JSON line to a file.
- `example-json` in `dopflow.task_providers`: a task board kept in a JSON file.

The package imports only from `dopflow.plugin`. Its tests use `dopflow.testing`. The walkthrough is the docs page "Writing a plugin".
