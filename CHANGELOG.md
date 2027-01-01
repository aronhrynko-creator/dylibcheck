# Changelog

## 0.1.0 - 2027-01-01

First version.

- Checks an `.app`, a folder or a `.dmg`.
- Finds libraries outside the app, missing libraries, parts that need a newer macOS than the app promises, and missing architectures.
- Follows the same lookup rules as dyld and shows the chain that leads to each problem.
- Notices symlinks that lead out of the app and system libraries that macOS does not have.
- Text and JSON reports, exit codes, annotations for GitHub and a ready GitHub Action.
