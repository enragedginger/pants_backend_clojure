# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Upgrading

**The options for building a deploy jar have a new name.** `[clojure-tools-build]` is now `[clojure-package]`:

- With the old name in `pants.toml`, every Pants command stops with "Invalid table name". An environment variable of the
  old name, such as `PANTS_CLOJURE_TOOLS_BUILD_COMPILE_JVM_OPTIONS`, is ignored without a word: look for one in your CI.
- `timeout` is the same as before.
- `compile_jvm_options` is now `jvm_options`. What was `jvm_options` has no counterpart: there is only one JVM now.
- `version`, `artifacts` and `lockfile` are gone, and so is the resolve `clojure-tools-build`. See "Changed".

No field or target was renamed or removed. What can change without a change of yours:

- **Tests load third-party libraries compiled ahead**, and no longer from source. The first run
  takes a little longer, and fetches every JAR of the resolve's lockfile. A test can behave
  differently, for example:
  - if it loads a library again, with `:reload` or after `remove-ns`, which does nothing to a
    precompiled library;
  - if a library looks at its surroundings in a macro or a `^:const`, such as an environment variable
    of the test or a file of yours, as it sees those of when it was compiled: `ENABLE_ANSI_COLORS`, set
    for the tests, has no effect on `io.aviso/pretty`. (Whether another library is there it sees as in
    your test, but for rare cases that the README names);
  - if a test defines a macro of a library anew before it loads another library that uses the macro;
  - if your own code turns assertions off, as a precompiled library that is loaded after it keeps
    its own.

  Name such a library in `[clojure-test-runner].precompile_exclude`. See "Precompiled libraries" in
  the README.
- **A test file fails if it ends the JVM**, also with the exit code 0. A test that calls a `-main` with
  `(System/exit 0)` at its end used to pass, whatever had failed before, and the tests after it did not
  run. `pants check` fails in the same way for a file that ends the JVM as it is loaded; set
  `skip_clojure_check=True` on a script that does.
- **Lint uses the nearest clj-kondo configuration.** Findings change if a module has a
  `.clj-kondo/config.edn` of its own that Pants sees. Other changes to `pants lint` can change them
  as well, in rarer cases. See "Fixed" and "Changed".
- **More dependencies are inferred**: Java classes that used to be left out as ambiguous. See
  "Fixed".
- **Inferred dependencies no longer depend on `.clj-kondo/config.edn`**, which matters in two cases:
  - With `:lint-as`, a macro of yours could be read as one that loads something, such as `clojure.core/import`.
    Name what such a macro loads in the `dependencies` of the target. One that was read as
    `clojure.core/comment` or the like hid the Java classes in it, and they are now inferred.
  - Files that `:exclude-files` names are analysed too. If one of them has the same namespace as another file, Pants
    warns that the namespace is ambiguous, and infers neither. Take such files out of the `sources` of their target.
- `pants generate-deps-edn` writes a longer comment at the top of the file. Generate yours again if
  CI compares it.
- A copy of, or link to, a directory of `:config-paths` that you keep in `.clj-kondo/` only so that Pants
  finds it can go.

### Fixed

- `pants lint` now uses the directories that `:config-paths` in `.clj-kondo/config.edn` names
  when they are outside `.clj-kondo/`, such as the `clj-kondo.exports` of a library in the same
  repository. They used to be left out without a word, and macros they configure were reported as
  unresolved symbols. A path in which Pants sees no files gives a warning.
- `pants lint` no longer loses the clj-kondo configuration that libraries ship when the
  repository has a `config.edn` two directories down in `.clj-kondo/`, such as
  `.clj-kondo/<org>/<lib>/config.edn`. Every macro that needed it was reported as unresolved.
- `pants lint` works with macros that are marked with `:clj-kondo/macroexpand-hook`, which clj-kondo
  can expand since version 2026.05.25. Each use of such a macro was reported as an error. This only
  concerns you if you set `[clj-kondo].version`: the default version is older.
- `pants lint` no longer misses findings where a macro that carries clj-kondo configuration is itself
  defined by such a macro.
- A `#_{:clj-kondo/ignore [...]}` hint in front of a Java call no longer makes clj-kondo crash
  while it analyses namespaces, which stopped dependency inference for the whole resolve.
- Dependency inference no longer reads `.clj-kondo/config.edn`, nor `:clj-kondo/config` on an `ns` form.
  They are about linting, and got in the way: hooks printed "not found while loading hook" for every
  file, some settings kept the analysis from being cached or had requires in `(comment ...)` blocks
  inferred, a broken file stopped `test`, `check`, `package` and `repl`, and each edit had all files
  analysed again. See "Upgrading" for what this can change.
- A Java class is no longer reported as ambiguous between artifacts that merely share a Maven
  group: their JARs say which of them has it. The dependency is now inferred, where before it was
  left out with a warning. The JARs also give the dependency where a class is not under its
  artifact's group, such as `org.quartz.Job` in `org.quartz-scheduler:quartz`, which used to be
  left out without a word unless the artifact set `packages`. A first-party `defrecord` or
  `deftype` class is no longer attributed to an artifact whose group is the start of its name, in
  a file that declares or requires the namespace of that class.
- A generic `target` named `resources` next to `src/` or `test/` no longer fails with
  `ClasspathSourceMissing`: the resources and files it groups are inferred instead.
- `pants check` gives code the `file`, `files` and `relocated_files` it depends on, as `pants test`
  does. Code that reads one as it is loaded failed in `check` alone.
- An error from clj-kondo during inference shows the end of its output.
- A compiled deploy jar built with `[jvm].reproducible_jars` runs its compiled code. Every file in
  the jar had the same time, and Clojure then compiles the source and passes over the classes: the
  application compiled itself, its libraries and Clojure each time it was started, and
  `direct_linking` had no effect. (`Created-By` now stays in the manifest of such a jar.) Such a
  build now runs with UTC as its time zone.
- A Clojure file of yours among `resources` that replaces a library's namespace is the one that a
  deploy jar loads, also when the library ships that namespace compiled. (A `.clj` file does not
  give way to a `.cljc` one: that is Clojure's own order.)
- A deploy jar has the Log4j 2 plugins of all its libraries. Each lists them in a file at the same
  path (`Log4j2Plugins.dat`), and one library's list was kept, so that Log4j did not find, for
  one, the `JsonTemplateLayout` of `log4j-layout-template-json`. The lists are merged now.
- On Pants 2.34, what an artifact depends on comes right after it in the order of a deploy jar's
  libraries, as on 2.33, also if it has no `jvm_artifact` of its own. Such JARs used to come last. This
  decides whose copy goes into the jar of a file that several libraries have.

### Added

- `pants run` of a `clojure_deploy_jar`: it packages the JAR and runs it as `java -jar` does, with
  the JDK that Pants manages. Arguments for the application go after `--`. With
  `restartable=True` on the target, the application is started again when its code changes
  ([#31](https://github.com/enragedginger/pants_backend_clojure/issues/31)).
- `[clj-kondo].library_configs_only` uses the clj-kondo configuration that libraries ship without
  analysing their code, to match a setup that runs `clj-kondo --copy-configs --skip-lint`.
- `aot_namespaces` on `clojure_deploy_jar` names namespaces to compile besides `main` and what that
  requires, such as those that the application loads at run time: `["my-app.handlers.**"]`.
- `manifest` on `clojure_deploy_jar` adds attributes to the JAR's manifest, such as `Add-Opens`.
- `[clojure-test-runner].precompile_libraries` and `precompile_exclude`: see "Changed".
- `clojure_git_dep`, a library at a commit of its git repository, and `pants fetch-git-deps`, which
  makes its JAR. See "`clojure_git_dep`" in the README.
- `[nrepl].extra_artifacts` and `[nrepl].middleware`: put an editor's nREPL middleware, such
  as CIDER's `cider-nrepl`, in the server that `pants repl --shell=nrepl` starts, without
  making it a dependency of your code. The artifacts are fetched without a lockfile and
  resolved together with nREPL. Both are meant to be set per developer, by an editor or in
  `~/.pants.rc`. See "Editor middleware" in `docs/repl-usage.md`.
- `pants export --resolve=<resolve>` of a JVM resolve writes its JARs to
  `dist/export/jvm/<resolve>/`, with a `classpath` file that has the resolve's source roots and
  those JARs. clojure-lsp can read it, without a `deps.edn`: see "IDE and Tooling Integration" in
  the README ([#30](https://github.com/enragedginger/pants_backend_clojure/issues/30)).

### Changed

- The plugin builds deploy jars itself, and no longer with tools.build. The application is compiled and the jar is
  written in one JVM, which takes less time. This needs Clojure 1.8 or newer. What changes in the jar:
  - `Created-By` in the manifest is `Pants Build System`, for compiled jars too.
  - All files have the time of the build, those of libraries as well.
  - Files whose names differ only in case, such as `META-INF/LICENSE` and a directory `META-INF/license/`, keep
    their names.
  - The classes of `provided` namespaces are left out in two cases where they used to stay: where a `gen-class` or
    `gen-interface` is inside another form or a macro, and where a provided JAR has the source of such a class.
  - The build stops if `-main` is only mentioned or declared, and not defined. Such a jar did not start.
- `pants test`, `check` and `package` no longer start clj-kondo again for each test file, checked file or
  jar to find out its namespaces. They use what dependency inference has found out.
- The plugin is tested against the release of Pants 2.34, where it was tested against a release
  candidate. In a large repository 2.34.0 is much the better choice: 2.33 can take minutes to
  start a test after some edits
  ([pantsbuild/pants#23737](https://github.com/pantsbuild/pants/pull/23737)).
- `pants test` compiles third-party Clojure libraries once, ahead, where the JVM of each test
  file used to compile those it loads. Test files start faster, and each is still cached by
  itself. A library that cannot be compiled ahead is loaded from source as before, and a warning
  names it. `[clojure-test-runner].precompile_exclude` leaves out the libraries you name, and
  `precompile_libraries = false` turns this off. With Java 8, or a Clojure before 1.10, nothing is
  compiled ahead. See "Precompiled libraries" in the README.
- Dependency inference has clj-kondo analyse first-party files about 32 at a time, where it
  used to start it once for each file. Inference is much faster in a large repository when
  nothing is cached.
- `pants lint` lints each file with the nearest `.clj-kondo/config.edn` above it, where it used to
  lint all files with the one at the root of the repository. So findings can change in a repository
  whose modules have a configuration of their own. Pants has to see these: put `"!.clj-kondo/"` in
  `[GLOBAL].pants_ignore.add`, and not `"!/.clj-kondo/"`. `[clj-kondo].nearest_config = false` turns
  this off. See "Linting with clj-kondo" in the README.
- `[clj-kondo].single_analysis_pass` makes linting after an edit faster in a large repository whose macros
  carry clj-kondo configuration in their metadata (`:clj-kondo/lint-as` and the like). Pants analyses all
  first-party files twice there. With this option it analyses the few files that may have such macros
  first, and then all files, usually once. It is off by default, because it can lead to wrong findings in code with
  `:refer :all` or certain hooks. See "Linting with clj-kondo" in the README.
- `pants check` prints one line for a file, `Loaded:`, `Failed to load` or `Skipped:`, without the counts
  and the summary ("Check PASSED") around it.
- The JUnit report of a test file that has no namespace is `TEST-app.nothing_test.xml`, and its suite
  `app.nothing_test`. Both had the file's extension in them, and the suite had slashes.

## [0.4.0] - 2026-12-09

This release comes from a review of the whole plugin. Most of it is fixes, and several of
them change what a build does. Read "Upgrading" before you take it.

### Upgrading

Each item is something that can change or break an existing repository.

**Options and fields that were renamed or removed**

- `[clojure-test-runner].args` and `[clojure-check].args` are now `jvm_options`. Each list
  element is one JVM option, with no shell-style splitting. A `pants.toml` with the old name
  fails with "Invalid option 'args'". `-Xmx` is refused there by Pants; use
  `[GLOBAL].process_per_child_memory_usage`.
- Removed options: `[clojure-check].use_aot` and `fail_on_warnings` (they did nothing),
  `[clj-kondo].use_cache`, and the whole `[clojure-infer]` scope (it was never registered).
- Removed fields: `experimental_provides_types` on the source and test targets, and `main` on
  `clojure_source` and `clojure_sources`. A BUILD file that sets them fails with an
  unrecognized-field error.
- Setting `[clojure-tools-build].version` or `[rebel-repl].version` to anything but the
  default now also needs a lockfile: set `lockfile` under the same heading and run
  `pants generate-lockfiles --resolve=clojure-tools-build` (or `rebel-repl`). Without it the
  goal stops and says so.

**Defaults that changed**

- `clojure_tests` takes `*_test.clj` and `*_test.cljc` by default and no longer `test_*.clj`.
  `clojure_sources` no longer leaves `test_*` files out. A real test in a file named
  `test_foo.clj` that relied on the default becomes a source and stops running: rename it or
  set `sources`.
- `[nrepl].port` defaults to 0, a free port that the OS picks, instead of 7888. The port is in
  the banner and in `.nrepl-port`. Set `[nrepl].port = 7888` to keep the old one.
- A test file that runs no tests and asserts nothing now fails. Move helper files to a
  `clojure_sources` target, or set `allow_no_tests=True` on the target (for one file, through
  `overrides`).

**Source roots**

- `pants repl` and `pants generate-deps-edn` now take source roots from Pants, as `test`,
  `check` and `package` always did. A repository with `src/` and `test/` that never configured
  `[source]` must set `root_patterns = ["src", "test"]` (or `marker_filenames`), or namespaces
  under `test/` no longer load in the REPL. `pants roots` shows what Pants has. Pants now warns,
  once per resolve, when Clojure files declare namespaces that cannot be loaded from its
  source roots, and says what to set.

**Dependency inference finds different things**

- Requires and imports inside `#?(:cljs ...)` and inside top-level `(comment ...)` blocks are
  no longer dependencies. A dev tool that only a comment block loads is no longer on the
  classpath or in deploy jars; depend on it from a dev-only target to have it in `pants repl`.
- First-party namespaces are found by the `ns` form a file declares, not by its path. Two files
  that declare one namespace in a resolve give an ambiguity warning and need an explicit
  dependency. A namespace that exists only in another resolve is no longer inferred.
- More third-party namespaces are inferred: libraries whose `ns` form carries metadata
  (data.json, tools.cli, tools.logging and most of clojure-contrib), `javax.*` artifacts, and
  Java classes used by full name without an `:import`. Expect new ambiguity warnings where two
  artifacts provide the same namespace or share a group; `packages=` on the right artifact or
  a `!` ignore settles each.
- A `packages=` pattern on a `jvm_artifact` now wins over what any JAR holds, and the most
  specific pattern wins. A broad pattern such as `clojure.**` claims other libraries'
  namespaces, so keep patterns narrow.
- A missing or unreadable lockfile for a resolve that Clojure targets use is an error, for
  `dependencies`, `dependents`, `peek` and `paths` as well as builds. A clj-kondo failure on one
  file fails inference for the resolve instead of silently giving no dependencies.
- A `jvm_artifact` that sets `packages=` still has its JAR read, so a pattern on a JAR that
  bundles other libraries no longer narrows it; put the pattern on the namespace's real owner.
- Only `resources`, `resource`, `files`, `file` and generic `target` targets named `resources`
  are inferred as the sibling `resources/` of a `src/` or `test/`. A `resources/BUILD` that
  does not parse fails inference instead of dropping the dependency.
- A broken `.clj-kondo/config.edn` in the repository fails inference, `check`, `package` and
  `repl` with clj-kondo's error.
- Run `pants dependencies ::` before and after the upgrade on a real repository and read the
  difference.

**Deploy jars**

- `provided` leaves out a provided target and what only it leads to. A dependency that the
  rest of the application also uses stays in the jar; earlier releases dropped it. Jars can get
  larger. To keep a shared library out, name it in `provided` too.
- Classes compiled from a provided library that ships source are left out with its JAR. Where
  the jar's compiled code refers to such a class by name (a record, a type, a protocol's
  interface), the library has to be supplied compiled where the jar runs.
- A first-party file now always beats a library's file of the same path. Between libraries the
  winner follows classpath order.
- Licence files of dependencies (`LICENSE`, `META-INF/LICENSE`) are kept and merged. They used
  to be left out of every jar.
- A provided Java or `resources` target is left out of the jar even when kept code depends on
  it.
- New errors when packaging: a main namespace with `:gen-class` and no `-main` function on a
  class that can only be started; and, for source-only jars, a path that is a file in one JAR
  and a directory in another, or a dependency JAR that cannot be read.
- Earlier releases documented direct linking as always on. Jars were never compiled with it,
  and still are not unless `direct_linking=True` is set.

**Lint and format**

- `pants lint` can report new findings: clj-kondo now sees your dependencies (arity checks and
  the like), cross-namespace checks between first-party files work, and the configs that
  libraries ship for their macros apply. `[clj-kondo].use_classpath = false` turns the
  dependency part off.
- `[clj-kondo].args` now take effect, and may not contain `--dependencies`, `--skip-lint`,
  `--cache` or `--cache-dir`.
- cljfmt failures (a file it cannot parse, rejected `[cljfmt].args`, an unreadable config) now
  fail `pants fmt` and `pants lint` instead of reporting no changes.
- Only `.cljfmt.edn` or `cljfmt.edn` at the repository root is used as cljfmt's config. A
  personal `~/.config/clj-kondo/config.edn` no longer affects `pants lint` or inference.

**Other**

- `pants check` starts a fresh JVM for each file, and results cached by 0.3.0 are not reused.
  Checks that passed wrongly on a reused JVM can fail after the upgrade.
- `pants check` prints `Loaded:`, `Failed to load` and `Skipped:` in plain ASCII.
- `pants generate-deps-edn` lists only the artifacts the resolve declares, at the lockfile's
  versions, and no longer every lockfile entry with `:exclusions [*/*]`. It refuses to
  overwrite a `deps.edn` it did not write unless `--overwrite` is passed, and stops with "No
  source root found" where a Clojure file has none.
- nREPL is started by its own command line, so `.nrepl.edn` and `~/.nrepl/nrepl.edn` are read.
  Middleware named there must be on the REPL classpath or the server does not start.

### Added

- `direct_linking` field on `clojure_deploy_jar` (default `False`).
- `overrides` field on `clojure_sources` and `clojure_tests`.
- `skip_clojure_check` field, and `[clojure-check].timeout` to stop a check that never
  finishes loading.
- `allow_no_tests` field on `clojure_test` and `clojure_tests`.
- JUnit XML reports: `pants test --test-report` writes one per Clojure test file under
  `dist/test/reports/`.
- `pants repl --shell=nrepl` writes `.nrepl-port` in the build root and removes it on exit.
  Arguments after `--` reach nREPL's command line.
- `[clojure-repl].jvm_options` and `[rebel-repl].jvm_options`. REPLs also get
  `[jvm].global_options`.
- `[clojure-tools-build].jvm_options`, `compile_jvm_options` (where `-Xmx` for a large compile
  goes) and `timeout` (default 600 seconds).
- tools.build and Rebel Readline are resolved from lockfiles shipped with the plugin, so their
  JARs are pinned with checksums.
- `[jvm].reproducible_jars` is honoured by deploy jars.
- Source-only jars (`main="clojure.main"`) are built by tools.build like compiled ones, and
  carry their dependencies' `META-INF/services`, `data_readers` and multi-release classes.
- A `(gen-class :name ... :main true)` form at the top level is accepted in place of the
  `:gen-class` clause of `ns`.
- The generated `deps.edn` has `:nrepl` and `:rebel` aliases that start (`clj -M:nrepl`), paths
  relative to the file, and resources directories.
- The plugin loads with `pants_backend_clojure` alone in `backend_packages`.
  `pants.backend.experimental.java` is needed only for Java sources.
- A Pants older than 2.33 gets an error that names the version needed.
- The wheel and the source archive include `LICENSE`.

### Fixed

- `skip_cljfmt`, `skip_clj_kondo` and `[clj-kondo].skip` now skip, and the two fields are
  accepted on `clojure_sources` and `clojure_tests`.
- `pants test` finds a test file's namespace as Clojure reads it: capitals or `!` in the name,
  an `ns` form in a comment above the real one, and metadata on the `ns` form no longer run
  the wrong namespace or fail to load.
- A namespace that fails to load, or a fixture that throws, prints its full error in the test
  output instead of the path of a temp file.
- `pants check` loads a file that has no `ns` form by its path, and names a file with several
  `ns` forms by the one at its path.
- `pants repl` takes its JDK from the requested targets, not from the alphabetically first
  Clojure target of the resolve.
- A top-level `src/` or `test/` gets the inferred dependency on its sibling `resources/`.
- The main class of a deploy jar is right for a `ns` form with metadata, a `:gen-class :name`
  with metadata or a dash, and is no longer read from comments.
- Providing an artifact no longer also leaves out one whose name begins the same way (`lib`
  and `lib_2.13`).
- tools.build's working files stay inside the Pants sandbox.
- clj-kondo no longer shares one cache across every run on the machine.
- The download mapping for a cljfmt binary that does not exist (macOS on Intel) is removed.
- `generate-deps-edn` writes repository URLs without their user and password, and does not
  print them in warnings.

## [0.3.0] - 2026-11-24

### Changed

- **Minimum Pants version is now 2.33.** The plugin is built and tested against
  Pants 2.33.2. Support for Pants 2.30 and 2.31 was dropped: those versions run
  on CPython 3.11, and Pants 2.32 and newer run on 3.14. Projects on an older
  Pants should upgrade Pants to 2.33 before taking this plugin release. The
  wheel now declares `Requires-Python: >=3.14`. No plugin code changed for
  this.
- The recommended Coursier pin (README, "Known Issues") is now the `v2.1.27`
  release instead of the `v2.1.25-M19` milestone. On Pants 2.33 the pin also
  needs `[jvm] jdk = "temurin:11"` and `tool_jdk = "temurin:11"`, because
  Coursier v2.1.27 rejects the `temurin:1.11` ids that Pants 2.33 uses by
  default. Its Linux x86_64 binary needs glibc 2.34 or newer and its
  Apple-silicon binary is built for macOS 15 or newer.
- Pants 2.32 and newer need a `pants` launcher (scie-pants) 0.13.2 or newer.
  Developing the plugin now needs CPython 3.14 (the regular build, not the
  free-threaded `3.14t`).

### Fixed

- clj-kondo lint now sees imported library configs. The whole `.clj-kondo/`
  tree is shipped to the sandbox (except `.clj-kondo/.cache`), so configs and
  hooks copied in with `clj-kondo --copy-configs` run under `pants lint` as
  they do in an editor. Previously only `config.edn` and `hooks/` were
  included, which produced false positives.
- clj-kondo and cljfmt now start reliably under local execution. The
  downloaded binaries are run by their sandbox-relative path (`./clj-kondo`,
  `./cljfmt`) instead of a bare name that depended on a `PATH` lookup. For
  `clojure_deploy_jar` this fixes a spurious "Could not find source file for
  main namespace" error caused by namespace analysis coming back empty.
- The nREPL startup message now reports the port the server actually bound
  instead of echoing the configured `[nrepl].port` value. With `port = 0`
  (OS-assigned ephemeral port) the message previously printed
  "nREPL server started on port 0". The `[nrepl].port` help text now also
  documents the `0` auto-select behavior.

## [0.2.4] - 2026-05-25

### Added

- `environment` field on `clojure_source(s)`, `clojure_test(s)` and `clojure_deploy_jar`, so
  tests and packaging can run in a configured Pants environment (for example remote
  execution) instead of always running locally.

## [0.2.3] - 2026-05-24

### Added

- **Concurrency-slot support for the test runner.** New
  `[clojure-test-runner].execution_slot_var` option (mirroring pytest's
  `[pytest].execution_slot_var`). When set, Pants assigns each concurrent
  Clojure test process a unique integer slot id (0..N-1, where N is the local
  process parallelism) and exposes it to the test JVM via the named env var.
  Tests can use this id to partition shared resources across parallel
  workers — e.g. compute a non-overlapping TCP port window per worker
  (`start = base + slot * size`), pick a private temp directory, or
  namespace a database under test.

  Implementation note: `JvmProcess` does not currently forward
  `execution_slot_variable` to the underlying `Process`, so the test rule
  does the forwarding itself with `dataclasses.replace` after
  `jvm_process(...)`.

### Fixed

- Improved error handling for missing local `jar=` files, with validation
  consolidated to a single failure point so misconfigured local JARs produce
  one clear error.
- The execution slot var is no longer forwarded to the debug-test process.

## [0.2.2] - 2026-04-04

### Added

- Dependency inference now parses both `.clj` and `.cljc` files when resolving
  `require`/`import` forms.
- Added an example-project list to the docs.

## [0.2.1] - 2026-03-28

### Added

- **JVM options for the test runner.** New `[clojure-test-runner].args` option
  lets you pass JVM flags (e.g. `-D` system properties) to test processes
  without resorting to the global `[jvm]` options.
- `file()` targets are now included in the Clojure test sandbox, so tests can
  read data files declared as dependencies.
- Non-Clojure `ClasspathEntryRequest` targets are now included on the
  `clojure_deploy_jar` classpath (#6).

### Fixed

- Tests now run correctly when metadata is present in the `ns` declaration.
- Excluded `META-INF/license` from uberjars to resolve a file/directory
  conflict during packaging (#4).

## [0.2.0] - 2026-03-22

### Added

- Runtime dependency inference and third-party dependency inference from the
  JVM lockfile.
- Miscellaneous dependency-inference and JAR-analysis improvements, with
  expanded integration test coverage (#2).

### Changed

- Faster linting.
- Updated clj-kondo and cljfmt to newer versions.
- Upgraded to Pants 2.30.0 and adopted the call-by-name rule API.

## [0.1.2] - 2026-03-13

### Added

- Documentation for generating `deps.edn`.
- A skill/workflow for updating the release version.

### Changed

- Split into multiple resolves to test the plugin against several Pants
  versions.

## [0.1.1] - 2026-03-13

### Changed

- Trimmed unnecessary dependencies.

## [0.1.0] - 2026-03-11

### Added

- Initial release of pants-backend-clojure
- **Target types**: `clojure_source`, `clojure_sources`, `clojure_test`, `clojure_tests`, `clojure_deploy_jar`
- **Dependency inference**: Automatic discovery from `require` and `import` forms
- **REPL support**: Interactive development with nREPL and rebel-readline
- **Testing**: Run `clojure.test` tests via `pants test`
- **Linting**: Static analysis with clj-kondo
- **Formatting**: Code formatting with cljfmt
- **Compilation checking**: Verify code compiles via `pants check`
- **Uberjar packaging**: Build executable JARs with AOT compilation and direct linking
- **Provided dependencies**: Maven-style provided scope for excluding runtime dependencies
- **JVM integration**: Works with Pants' JVM support for mixed Clojure/Java projects
