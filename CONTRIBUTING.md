# Contributing to pants-backend-clojure

Thanks for your interest in contributing!

## Filing Issues

Please open a GitHub issue for bug reports or feature requests. Include:

- Pants version and plugin version
- Steps to reproduce (for bugs)
- Expected vs actual behavior

## Running Tests

```bash
pants test pants-plugins::
```

## Submitting Pull Requests

1. Fork the repository and create a branch
2. Make your changes
3. Ensure all tests pass with `pants test pants-plugins::`
4. Submit a pull request with a clear description of the change

## Development Setup

You'll need:

- Python 3.14 (the regular build, not the free-threaded `3.14t`; see "Python interpreter for
  the resolves" in [docs/releasing.md](docs/releasing.md) if both are installed)
- Pants 2.33.2 (pinned in `pants.toml`; needs the `pants` launcher, scie-pants, 0.13.2 or newer)
- `zip` and `unzip`

Pants downloads the JDKs that the tests and the example projects use.

## Trying a Change in Another Repository

To try a changed plugin in another Pants project before it is published, there are two ways.

### Quick: `pythonpath`

Load the plugin from its source, with no build step. In the other project's `pants.toml`:

```toml
[GLOBAL]
pythonpath = ["/path/to/pants-backend-clojure/pants-plugins"]
backend_packages = [
    "pants_backend_clojure",
]
```

A running Pants daemon keeps the plugin code that it started with. So after a change to the plugin,
restart the other project's daemon, or run its commands with `--no-pantsd`.

This does not test the packaging or the metadata of the plugin.

### Complete: a local wheel

This tests the package as it is distributed. First raise `PLUGIN_VERSION` in `pants-plugins/BUILD` to one
that is not published, such as `X.Y.Z.dev0`, and do not commit that. With a published version Pants may
install that one from PyPI, without saying so. Then build the wheel in this repository:

```bash
pants package pants-plugins:wheel
```

In the other project's `pants.toml`, with that version:

```toml
[GLOBAL]
plugins = ["pants-backend-clojure==X.Y.Z.dev0"]
backend_packages = [
    "pants_backend_clojure",
]

[python-repos]
find_links = [
    "file:///path/to/pants-backend-clojure/dist",
]
```

After you build the wheel again, run Pants once with `--no-pantsd --no-local-cache` in the other
project. Pants remembers the plugins that it has resolved by their requirement
(`pants-backend-clojure==X.Y.Z.dev0`), not by what is in the wheel. Otherwise it does not install a wheel
again that has the same version. (`[GLOBAL].plugins_force_resolve` does not change that.)

## License

By contributing, you agree that your contributions will be licensed under the Apache License 2.0.
