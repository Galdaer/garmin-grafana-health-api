# Contributing

Contributions are welcome, especially connectors for sources the maintainer can't test. The full guide, including how a connector fits in, is in the [Contributing section of the README](README.md#contributing).

In short:

- Questions and ideas go in [Discussions](https://github.com/Galdaer/stat-check/discussions); Issues are for bugs.
- Run `python -m pytest -q tests` and `python -m pytest -q tests_http` before opening a pull request.
- Write through `db.write_points` so both database backends work, and add unit tests with external APIs stubbed.
- Contributions are distributed under both the AGPL-3.0 and the commercial license (see [LICENSE](LICENSE)).
